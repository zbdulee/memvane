// The affected-test selection (scripts/affected_tests.mjs, scripts/affected_refs.py):
// a synthetic repository pins the plan for each kind of change, and the real
// repository keeps every domain runner, context and test file classified and
// selects the real readers of fixtures, documents and scripts.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DYNAMIC_RESOLVED, FILL, FOCUSED_SECONDS, GATED, MAINTENANCE, REPO_GUARDS, changedFiles, classifyChange, contextNames,
  focusedEnv, judgeBatch, lastGuardResult, missingModules, packBatches, parseArgs, plan, planFor, runCommand,
  runnerModules, scanRefs,
} from '../../scripts/affected_tests.mjs';
import { runnerFiles, standaloneTestFiles } from '../support/parts.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const RUNNER = "import { runDomain } from '../../../tests/support/runner.mjs';\n";

// kernel <- store <- wiki/card <- recall (a lazy import); ui <- entry <- hooks; nothing imports recall or ui.
const FIXTURE = {
  'tests/structure/context-map.json': JSON.stringify({
    contexts: { kernel: 0, store: 1, 'wiki/card': 2, recall: 3, ui: 4 }, entrypoints: [], modules: {},
  }),
  'tests/support/case.py': 'import memvane.kernel.paths\n',
  'tests/support/durations.json': JSON.stringify({
    'memvane/store/tests/unit/test_store.py': 500, 'memvane/recall/tests/unit/test_recall.py': 1000,
  }),
  'tests/structure/static.test.mjs': '',
  'tests/structure/doc-links.test.mjs': '',
  'tests/structure/test-timing.test.mjs': '',
  'tests/memvane-naming-guard.test.mjs': '',
  'tests/e2e/hook.test.mjs': "spawnSync('bash', [join(ROOT, 'hooks', 'run-hook')]);\n",
  'tests/e2e/sync-profile-scale.test.mjs': "spawnSync('python3', ['tests/e2e/scale.py']);\n",
  'tests/e2e/scale.py': 'from memvane.store import api\n',
  'hooks/run-hook': '#!/bin/sh\npython3 "$ROOT/entry/run.py" "$@"\n',
  'entry/run.py': 'def main():\n    from memvane.ui import api\n',
  'docs/guide.md': '# Guide\n',
  'memvane/__init__.py': '',
  'memvane/kernel/paths.py': '"""memvane.ui is named in a docstring only."""\nROOT = "x"\n',
  'memvane/kernel/tests/unit/test_paths.py': 'from memvane.kernel import paths\n',
  'memvane/store/api.py': 'from memvane.kernel.paths import ROOT\nfrom . import view\n',
  'memvane/store/view.py': 'from ..kernel import paths\n',
  'memvane/store/tests/unit/test_store.py': 'from memvane.store import api\n',
  'memvane/store/tests/fixtures/old_rows.json': '[]\n',
  'memvane/wiki/card/api.py': 'from memvane.store.api import ROOT\n',
  'memvane/wiki/card/tests/unit/test_card.py': 'import memvane.wiki.card.api\n',
  'memvane/recall/api.py': 'def search():\n    from memvane.wiki.card import api\n',
  'memvane/recall/tests/unit/test_recall.py': 'from unittest import mock\nP = mock.patch("memvane.recall.api.search")\n',
  'memvane/ui/api.py': 'def serve():\n    return 1\n',
  'memvane/ui/tests/unit/test_ui.py': 'import memvane.ui.api\nRUN = "entry/run.py"\n',
};
for (const domain of ['kernel', 'store', 'wiki/card', 'recall', 'ui']) {
  FIXTURE[`memvane/${domain}/tests/run.test.mjs`] = RUNNER;
}

function withFixture(body, extra = {}) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'memvane-affected-')));
  try {
    for (const [path, text] of Object.entries({ ...FIXTURE, ...extra })) {
      mkdirSync(dirname(join(root, path)), { recursive: true });
      writeFileSync(join(root, path), text);
    }
    return body(root);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

const runner = (domain) => `memvane/${domain}/tests/run.test.mjs`;
const files = (result) => result.tests.map((t) => t.file).sort();
const runnersIn = (result) => files(result).filter((f) => f.endsWith('/run.test.mjs'));

let real = null;
// The real repository's inputs, scanned once.
function realInputs() {
  real ??= {
    scan: scanRefs(ROOT),
    contextMap: JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8')),
    durations: JSON.parse(readFileSync(join(ROOT, 'tests/support/durations.json'), 'utf8')),
    runners: runnerFiles(ROOT),
    standalone: standaloneTestFiles(ROOT),
    root: ROOT,
  };
  return real;
}
const realPlan = (changed, extra = {}) => plan({ ...realInputs(), changed, ...extra });

test('a domain-internal file selects its domain and the domains that import it, a lazy import included', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    assert.equal(result.scope, 'selected');
    assert.deepEqual(result.affected, ['recall', 'store', 'wiki/card']);
    assert.deepEqual(files(result), [
      runner('recall'), runner('store'), runner('wiki/card'),
      'tests/memvane-naming-guard.test.mjs', 'tests/structure/static.test.mjs',
    ]);
    assert.deepEqual(result.skipped, [{ file: 'tests/e2e/sync-profile-scale.test.mjs', reason: GATED['tests/e2e/sync-profile-scale.test.mjs'] }]);
  });
});

test('a domain api selects the domains above it, not the ones below', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/wiki/card/api.py'] });
    assert.deepEqual(result.affected, ['recall', 'wiki/card']);
    assert.deepEqual(runnersIn(result), [runner('recall'), runner('wiki/card')]);
  });
});

test('a docstring that names a domain is not an import', () => {
  withFixture((root) => {
    assert.deepEqual(planFor(root, { files: ['memvane/ui/api.py'] }).affected, ['entry', 'hooks', 'ui']);
    const result = planFor(root, { files: ['memvane/kernel/paths.py'] });
    assert.deepEqual(result.affected, ['kernel', 'recall', 'store', 'wiki/card']);
    assert.ok(!files(result).includes(runner('ui')));
  });
});

test('a product domain reached by an entry point selects the end-to-end file that spawns it', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/ui/api.py'] });
    assert.deepEqual(files(result), [
      runner('ui'), 'tests/e2e/hook.test.mjs', 'tests/memvane-naming-guard.test.mjs', 'tests/structure/static.test.mjs',
    ]);
  });
});

test('a runner does not follow a spawned entry point to every domain, but runs when that file changes', () => {
  withFixture((root) => {
    assert.ok(!files(planFor(root, { files: ['memvane/ui/api.py'] })).includes(runner('store')));
    const result = planFor(root, { files: ['entry/run.py'] });
    assert.match(result.tests.find((t) => t.file === runner('ui')).reason, /^names entry\/run\.py/);
  });
});

test('a test file selects only its runner and the test-file guards', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/tests/unit/test_store.py'] });
    assert.deepEqual(result.affected, []);
    assert.deepEqual(files(result), [runner('store'), 'tests/structure/static.test.mjs', 'tests/structure/test-timing.test.mjs']);
  });
});

test('a fixture no scanner reads still runs its domain runner', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/tests/fixtures/old_rows.json'] });
    assert.equal(result.scope, 'selected');
    assert.deepEqual(runnersIn(result), [runner('store')]);
  });
});

test('shared test support widens to every runner and standalone file', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['tests/support/case.py'] });
    assert.equal(result.scope, 'full');
    assert.deepEqual(files(result), [
      ...['kernel', 'recall', 'store', 'ui', 'wiki/card'].map(runner),
      'tests/e2e/hook.test.mjs', 'tests/memvane-naming-guard.test.mjs', 'tests/structure/doc-links.test.mjs',
      'tests/structure/static.test.mjs', 'tests/structure/test-timing.test.mjs',
    ].sort());
  });
});

test('documents alone select the document guards', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['docs/guide.md'] });
    assert.deepEqual(files(result), [
      'tests/memvane-naming-guard.test.mjs', 'tests/structure/doc-links.test.mjs', 'tests/structure/static.test.mjs',
    ]);
  });
});

test('a memvane path outside every context of the map widens to the full set', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/newdom/api.py'] });
    assert.equal(result.scope, 'full');
    assert.match(result.changes[0].reason, /outside every context/);
    assert.equal(runnersIn(result).length, 5);
  });
});

test('a test helper no test reaches widens to the full set', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['tests/e2e/orphan_helper.py'] });
    assert.equal(result.scope, 'full');
    assert.match(result.widen[0], /no test reaches or names it/);
  }, { 'tests/e2e/orphan_helper.py': 'X = 1\n' });
});

test('a source file the scanner cannot parse widens to the full set; a declared encoding is read', () => {
  withFixture((root) => {
    writeFileSync(join(root, 'memvane/store/latin.py'),
      Buffer.from('# -*- coding: latin-1 -*-\nfrom memvane.wiki.card import api\nX = "\xe9"\n', 'latin1'));
    const scan = scanRefs(root);
    assert.deepEqual(scan.unparsed.map((u) => u.file), ['memvane/store/broken.py']);
    assert.ok(scan.refs['memvane/store/latin.py'].includes('memvane.wiki.card.api'));
    const result = planFor(root, { files: ['memvane/ui/api.py'] });
    assert.equal(result.scope, 'full');
    assert.match(result.widen.join('\n'), /broken\.py: the scanner could not parse it/);
  }, { 'memvane/store/broken.py': 'def (:\n' });
});

test('a product module with an unresolved dynamic import is affected by every product change', () => {
  withFixture((root) => {
    assert.deepEqual(scanRefs(root).dynamic, ['memvane/ui/plugins.py']);
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    assert.ok(result.affected.includes('ui'), result.affected.join(' '));
    assert.ok(runnersIn(result).includes(runner('ui')));
  }, { 'memvane/ui/plugins.py': 'import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n' });
});

test('batches follow recorded durations: above 900 s runs alone on the long limit, between the fill and 900 s alone on the focused one', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    assert.deepEqual(result.batches.filter((b) => b.script === 'test:focused:long').map((b) => b.files), [[runner('recall')]]);
    for (const batch of result.batches.filter((b) => b.script === 'test:focused' && b.files.length > 1)) {
      assert.ok(batch.seconds <= FOCUSED_SECONDS * FILL, JSON.stringify(batch));
    }
    assert.deepEqual(result.batches.flatMap((b) => b.files).sort(), files(result));
  });
  const packed = packBatches([{ file: 'a', seconds: 700 }, { file: 'b', seconds: 30 }, { file: 'c', seconds: 20 }]);
  assert.deepEqual(packed.map((b) => [b.script, b.files]), [['test:focused', ['a', 'c']], ['test:focused', ['b']]]);
  const edge = packBatches([{ file: 'mid', seconds: 800 }, { file: 'big', seconds: 950 }, { file: 'small', seconds: 10 }]);
  assert.deepEqual(edge.map((b) => [b.script, b.files]),
    [['test:focused:long', ['big']], ['test:focused', ['mid']], ['test:focused', ['small']]]);
});

test('the run mode judges a batch by its last guardResult line, its exit code and the recorded modules', () => {
  const out = [
    '{"guardResult":1,"status":"refused","reason":"development_job_busy"}',
    'test output {"guardResult":1}',
    '{"guardResult":1,"status":"passed","completed":true}',
    'a descendant line after the result',
  ].join('\n');
  assert.deepEqual(lastGuardResult(out), { guardResult: 1, status: 'passed', completed: true });
  assert.equal(lastGuardResult('no result\n'), null);
  const tests = [{ file: 'r', modules: ['m/a.py', 'm/b.py'] }];
  const rows = `${JSON.stringify({ module: 'm/a.py', status: 'pass' })}\n${JSON.stringify({ module: 'm/b.py', status: 'pass' })}\n`;
  assert.deepEqual(judgeBatch({ code: 0, result: { status: 'passed' } }, tests, rows), { status: 'passed', code: 0 });
  assert.equal(judgeBatch({ code: 0, result: { status: 'passed' } }, tests, rows.split('\n')[0]).status, 'incomplete');
  assert.deepEqual(judgeBatch({ code: 124, result: { status: 'stopped', reason: 'wall_time_budget' } }, tests, rows),
    { status: 'stopped', reason: 'wall_time_budget', code: 124 });
  assert.deepEqual(judgeBatch({ code: 75, result: { status: 'refused', reason: 'development_hold' } }, tests, ''),
    { status: 'refused', reason: 'development_hold', code: 75 });
  assert.equal(judgeBatch({ code: 0, result: null }, tests, rows).status, 'no_guard_result');
  assert.equal(judgeBatch({ code: 3, result: { status: 'passed' } }, tests, rows).code, 3);
});

test('a guard exit code reaches the caller and a descendant holding stdout does not keep the step open', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-run-'));
  const pidFile = join(dir, 'pid');
  try {
    const stopped = await runCommand('sh', ['-c', `echo '{"guardResult":1,"status":"stopped","reason":"wall_time_budget"}'; exit 124`],
      { cwd: dir, env: process.env, echo: false });
    assert.equal(stopped.code, 124);
    assert.equal(stopped.result.reason, 'wall_time_budget');
    const held = await runCommand('sh', ['-c', `sleep 30 & echo $! > '${pidFile}'; echo '{"guardResult":1,"status":"passed"}'; exit 0`],
      { cwd: dir, env: process.env, echo: false, drainSeconds: 0.2 });
    assert.equal(held.code, 0);
    assert.equal(held.result.status, 'passed');
    const pid = Number(readFileSync(pidFile, 'utf8'));
    // The step ended while the descendant still holds the pipe.
    assert.doesNotThrow(() => process.kill(pid, 0));
    process.kill(pid, 'SIGKILL');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('an inherited part filter runs no module; the batch environment drops it and every module records a pass', () => {
  const file = runner('vectorcache');
  const modules = runnerModules(file, ROOT);
  assert.ok(modules.length > 0);
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-part-'));
  try {
    const run = (env, rows) => {
      const r = spawnSync(process.execPath, ['--test', '--test-concurrency=1', file], { cwd: ROOT, env, encoding: 'utf8', timeout: 300000 });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.match(r.stdout, /ℹ tests \d+/);
      return existsSync(rows) ? readFileSync(rows, 'utf8') : '';
    };
    const base = { ...process.env, QMD_SETUP_GUARD_FIXTURE: '1', QMD_REAL_MODEL_TESTS: '' };
    // A nested `node --test` that inherits the outer run's context reports to it instead of running.
    delete base.NODE_TEST_CONTEXT;
    const inheritedRows = join(dir, 'inherited.jsonl');
    const inherited = { ...focusedEnv(base, inheritedRows), MEMVANE_TEST_PART: '5/5' };
    assert.deepEqual(missingModules([{ modules }], run(inherited, inheritedRows)), modules);
    const cleanRows = join(dir, 'clean.jsonl');
    const clean = focusedEnv({ ...base, MEMVANE_TEST_PART: '5/5', MEMVANE_SCALE_TESTS: '1' }, cleanRows);
    assert.equal(clean.MEMVANE_TEST_PART, undefined);
    assert.deepEqual(missingModules([{ modules }], run(clean, cleanRows)), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('the guard or its unit tests add the guard unit step', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['tests/guard/development_guard_test.py'] });
    assert.deepEqual(result.commands.map((c) => c.script), ['test:guard-unit']);
    assert.equal(result.scope, 'selected');
  });
  assert.deepEqual(realPlan(['scripts/development_guard.py']).commands.map((c) => c.script), ['test:guard-unit']);
});

test('worktree mode compares the working tree with untracked files; commit mode compares HEAD only', () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'memvane-affected-git-')));
  const git = (...args) => {
    const r = spawnSync('git', ['-C', root, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args], { encoding: 'utf8' });
    assert.equal(r.status, 0, r.stderr);
  };
  try {
    git('init', '-q', '-b', 'main');
    writeFileSync(join(root, 'a.py'), 'A = 1\n');
    git('add', 'a.py');
    git('commit', '-q', '-m', 'base');
    git('checkout', '-q', '-b', 'feature');
    writeFileSync(join(root, 'a.py'), 'A = 2\n');
    writeFileSync(join(root, 'odd "name".py'), 'B = 1\n');
    git('add', 'a.py', 'odd "name".py');
    git('commit', '-q', '-m', 'change');
    writeFileSync(join(root, 'a.py'), 'A = 1\n');
    writeFileSync(join(root, 'untracked.py'), 'C = 1\n');
    const worktree = changedFiles(root, { base: 'main', mode: 'worktree' });
    assert.deepEqual(worktree.files, ['odd "name".py', 'untracked.py']);
    assert.equal(worktree.input.dirty, true);
    assert.deepEqual(changedFiles(root, { base: 'main', mode: 'worktree', untracked: false }).files, ['odd "name".py']);
    const commit = changedFiles(root, { base: 'main', mode: 'commit' });
    assert.deepEqual(commit.files, ['a.py', 'odd "name".py']);
    assert.equal(commit.input.head.length, 40);
    assert.throws(() => parseArgs(['--files', '']), /at least one path/);
    assert.throws(() => parseArgs(['--mode', 'head']), /worktree or commit/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('every domain runner has a context in the map and every context has a runner', () => {
  const contexts = Object.keys(JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8')).contexts).sort();
  const runners = runnerFiles(ROOT).map((f) => f.slice('memvane/'.length, -'/tests/run.test.mjs'.length)).sort();
  assert.deepEqual(runners, contexts);
  assert.deepEqual(realPlan(['docs/settings.md']).errors, []);
});

test('the real repository: a deleted domain runner fails the plan and runs the suite-structure checks', () => {
  const gone = runner('vectorcache');
  const { runners } = realInputs();
  const result = realPlan([gone], { runners: runners.filter((r) => r !== gone), exists: (p) => p !== gone });
  assert.deepEqual(result.errors, ['context vectorcache has no memvane/vectorcache/tests/run.test.mjs']);
  for (const file of ['tests/structure/affected-tests.test.mjs', 'tests/structure/test-parts.test.mjs', 'tests/structure/doc-links.test.mjs']) {
    assert.ok(files(result).includes(file), file);
  }
});

test('the real repository: fixtures, documents and scripts select the tests that read them', () => {
  const cases = [
    ['memvane/learning/tests/fixtures/default_renewal_1_0_16.py.txt', runner('learning')],
    ['docs/settings.md', 'tests/docs/cost-budget-docs.test.mjs'],
    ['docs/privacy.md', 'tests/oss-launch-readiness.test.mjs'],
    ['docs/dev/learning-state.md', 'tests/structure/learning-state.test.mjs'],
    ['docs/dev/contexts/working-rules.md', 'tests/manual-skills.test.mjs'],
    ['skills/logs/scripts/logs.py', runner('diagnostics')],
    ['scripts/render_learning_state.py', 'tests/structure/learning-state.test.mjs'],
  ];
  for (const [changed, expected] of cases) {
    const result = realPlan([changed]);
    assert.equal(result.scope, 'selected', `${changed}: ${result.widen.join('; ')}`);
    assert.ok(files(result).includes(expected), `${changed} -> ${expected}`);
  }
  // A link target that disappears runs the link check.
  const deleted = realPlan(['memvane/learning/wiki_card_budget.py'], { exists: () => false });
  assert.ok(files(deleted).includes('tests/structure/doc-links.test.mjs'));
  // hermes_adapter spawns entry/run.py: a change to it reaches the adapter.
  assert.ok(realPlan(['entry/run.py']).affected.includes('hermes_adapter'));
});

test('every product Python module of the repository belongs to a domain, and the scanner reads every source file', () => {
  const { scan, contextMap } = realInputs();
  const contexts = contextNames(contextMap);
  const bases = new Set(['memvane/__init__.py', 'memvane/wiki/__init__.py']);
  const unowned = Object.keys(scan.refs)
    .filter((f) => f.startsWith('memvane/') && f.endsWith('.py') && !bases.has(f))
    .filter((f) => !['product', 'test'].includes(classifyChange(f, contexts).kind));
  assert.deepEqual(unowned, []);
  assert.deepEqual(scan.unparsed, []);
  for (const file of Object.keys(DYNAMIC_RESOLVED)) assert.ok(scan.dynamic.includes(file), `stale DYNAMIC_RESOLVED entry ${file}`);
  for (const file of Object.keys(MAINTENANCE)) assert.ok(existsSync(join(ROOT, file)), `stale MAINTENANCE entry ${file}`);
});

test('the real repository: a leaf domain stays narrow, the kernel reaches every runner, documents run no runner', () => {
  const { runners, standalone } = realInputs();
  const ui = runnersIn(realPlan(['memvane/ui/lifecycle.py']));
  assert.ok(ui.includes(runner('ui')));
  assert.ok(!ui.includes(runner('store')) && !ui.includes(runner('kernel')), ui.join(' '));
  // vectorcache names no other memvane module, so only it may stay out of a kernel change.
  const kernel = runnersIn(realPlan(['memvane/kernel/memvane_paths.py']));
  assert.deepEqual(runners.filter((r) => !kernel.includes(r) && r !== runner('vectorcache')), []);
  assert.deepEqual(runnersIn(realPlan(['docs/architecture.md'])), []);
  for (const [file] of REPO_GUARDS) assert.ok(standalone.includes(file), file);
  for (const file of Object.keys(GATED)) assert.ok(standalone.includes(file), file);
});
