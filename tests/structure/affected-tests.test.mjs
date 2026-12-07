// The affected-test selection (scripts/affected_tests.mjs, scripts/affected_refs.py):
// a synthetic repository pins the plan for each kind of change, and the real
// repository keeps every domain runner, context and test file classified, selects
// the real readers of fixtures, documents and scripts, and stays narrow for a leaf
// change.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FILL, FOCUSED_SECONDS, FULL_RULES, GATED, HARNESS, MAINTENANCE, REPO_GUARDS, changedFiles, classifyChange,
  commitInputProblem, contextNames, focusedEnv, judgeBatch, lastGuardResult, missingModules, moduleSelection,
  nodeTestFiles, packBatches, parseArgs, plan, planFor, runCommand, runPlan, runnerModules, scanRefs,
} from '../../scripts/affected_tests.mjs';
import { runnerFiles, standaloneTestFiles } from '../support/parts.mjs';
import { moduleFilter } from '../support/runner.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const RUNNER = "import { runDomain } from '../../../tests/support/runner.mjs';\n";

// entry/run.py dispatches its commands through TARGETS, as the real one does.
const RUN = `import importlib
import sys

TARGETS = {
    'ui': ('memvane.ui.cli:main', (), True),
    'setup': ('memvane.app.setup_entry:main', (), True),
}


def main():
    target, prefix, pass_argv = TARGETS[sys.argv[1]]
    module_name, function_name = target.split(':', 1)
    return getattr(importlib.import_module(module_name), function_name)()
`;

// kernel <- store <- wiki/card <- recall (a lazy import). The ui command runs ui/cli -> ui/view; the setup
// command runs app/setup_entry -> store. hooks/run-hook runs the ui command.
const FIXTURE = {
  'tests/structure/context-map.json': JSON.stringify({
    contexts: { kernel: 0, settings: 1, store: 2, 'wiki/card': 3, recall: 4, ui: 5, app: 6 }, entrypoints: [], modules: {},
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
  'hooks/run-hook': '#!/bin/sh\n# entry/run.py setup is not what this hook runs.\npython3 "$ROOT/entry/run.py" ui "$@"\n',
  'entry/run.py': RUN,
  'docs/guide.md': '# Guide\n',
  'skills/query/SKILL.md': '# Query\n',
  'memvane/__init__.py': '',
  'memvane/kernel/paths.py': 'ROOT = "x"\n',
  'memvane/kernel/tests/unit/test_paths.py': 'from memvane.kernel import paths\n',
  'memvane/store/api.py': 'from memvane.kernel.paths import ROOT\nfrom . import view\n',
  'memvane/store/view.py': '"""memvane.ui is named in a docstring only."""\nX = 1\n',
  'memvane/store/tests/unit/test_store.py': 'from memvane.store import api\n',
  'memvane/store/tests/fixtures/old_rows.json': '[]\n',
  'memvane/wiki/card/api.py': 'from memvane.store.api import ROOT\n',
  'memvane/wiki/card/tests/unit/test_card.py': 'import memvane.wiki.card.api\n',
  'memvane/recall/api.py': 'def search():\n    from memvane.wiki.card import api\n',
  'memvane/recall/tests/unit/test_recall.py': 'from unittest import mock\nP = mock.patch("memvane.recall.api.search")\n',
  'memvane/ui/cli.py': 'def main():\n    from memvane.ui import view\n',
  'memvane/ui/view.py': 'def page():\n    return 1\n',
  'memvane/ui/tests/unit/test_view.py': 'import memvane.ui.view\n',
  'memvane/ui/tests/unit/test_cli.py': 'import subprocess\nsubprocess.run(["python3", "entry/run.py", "ui"])\n',
  'memvane/app/setup_entry.py': 'def main():\n    from memvane.store import api\n',
  'memvane/app/tests/unit/test_setup.py': 'import subprocess\nsubprocess.run(["python3", "entry/run.py", "setup"])\n',
  'memvane/app/tests/unit/test_plain.py': 'X = 1\n',
};
for (const domain of ['kernel', 'settings', 'store', 'wiki/card', 'recall', 'ui', 'app']) {
  FIXTURE[`memvane/${domain}/tests/run.test.mjs`] = RUNNER;
}

function withFixture(body, extra = {}) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'memvane-affected-')));
  try {
    for (const [path, text] of Object.entries({ ...FIXTURE, ...extra })) {
      if (text === null) continue;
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
const modulesOf = (result, domain) => result.tests.find((t) => t.file === runner(domain))?.modules || [];
const reasonOf = (result, file) => result.tests.find((t) => t.file === file)?.reason;
const unit = (domain, name) => `memvane/${domain}/tests/unit/${name}`;
const GUARDS = ['tests/memvane-naming-guard.test.mjs', 'tests/structure/static.test.mjs', 'tests/structure/test-timing.test.mjs'];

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

test('a domain file selects the modules that reach it, a lazy import and a command that runs it included', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    assert.equal(result.scope, 'selected');
    // entry/run.py names every target module, so a module that imports it may run any of them.
    assert.deepEqual(result.affected, ['cmd:setup', 'entry/run.py', 'memvane/app/setup_entry.py', 'memvane/recall/api.py',
      'memvane/store/api.py', 'memvane/store/view.py', 'memvane/wiki/card/api.py']);
    assert.deepEqual(files(result), [runner('app'), runner('recall'), runner('store'), runner('wiki/card'), ...GUARDS].sort());
    // Only the module that runs the setup command, not the rest of the app runner.
    assert.deepEqual(modulesOf(result, 'app'), [unit('app', 'test_setup.py')]);
    assert.match(reasonOf(result, runner('app')), /^runs entry\/run\.py setup/);
    assert.deepEqual(result.skipped, [{ file: 'tests/e2e/sync-profile-scale.test.mjs', reason: GATED['tests/e2e/sync-profile-scale.test.mjs'] }]);
  });
});

test('a leaf command change selects the modules that run that command, not those that run another', () => {
  withFixture((root) => {
    const ui = planFor(root, { files: ['memvane/ui/view.py'] });
    assert.deepEqual(files(ui), [runner('ui'), 'tests/e2e/hook.test.mjs', ...GUARDS].sort());
    assert.deepEqual(modulesOf(ui, 'ui'), [unit('ui', 'test_cli.py'), unit('ui', 'test_view.py')]);
    assert.match(reasonOf(ui, 'tests/e2e/hook.test.mjs'), /^reaches affected hooks\/run-hook/);
    // The hook's comment names the setup command; a comment runs nothing.
    const setup = planFor(root, { files: ['memvane/app/setup_entry.py'] });
    assert.deepEqual(files(setup), [runner('app'), ...GUARDS].sort());
    assert.deepEqual(modulesOf(setup, 'app'), [unit('app', 'test_setup.py')]);
    // A docstring that names a module is not an import.
    assert.ok(!files(ui).includes(runner('store')));
  });
});

test('product Python runs an entry point only from a process it waits on; a detached launch or a stored command is a record', () => {
  const launch = (call) => `import subprocess\n\ndef go():\n    ${call}\n`;
  const cases = [
    ['subprocess.run(["python3", "entry/run.py", "ui"])', true],
    ['subprocess.Popen(["python3", "entry/run.py", "ui"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)', false],
    ['HOOK = ["python3", "entry/run.py", "ui"]', false],
  ];
  for (const [call, runs] of cases) {
    withFixture((root) => {
      const result = planFor(root, { files: ['memvane/ui/view.py'] });
      assert.equal(result.affected.includes('memvane/app/setup_entry.py'), runs, call);
      assert.equal(modulesOf(result, 'app').includes(unit('app', 'test_setup.py')), runs, call);
    }, {
      'memvane/app/notify.py': launch(call),
      'memvane/app/setup_entry.py': 'def main():\n    from memvane.store import api\n    from memvane.app import notify\n',
    });
  }
});

test('an entry wrapper call reaches the command it names; a computed command reaches every command', () => {
  const wake = (arg) => `import subprocess\nfrom memvane.app.bundle import entry_argv\n\ndef go(name):\n    subprocess.run(entry_argv(${arg}))\n`;
  for (const [arg, unknown] of [['"ui"', false], ['name', true]]) {
    withFixture((root) => {
      const scan = scanRefs(root);
      assert.equal(scan.entryUnknown.includes('memvane/app/wake.py'), unknown);
      // A store change reaches the setup command only: the wake module runs it only when its command is computed.
      const store = planFor(root, { files: ['memvane/store/view.py'] });
      assert.equal(modulesOf(store, 'app').includes(unit('app', 'test_wake.py')), unknown, arg);
      const ui = planFor(root, { files: ['memvane/ui/view.py'] });
      assert.ok(modulesOf(ui, 'app').includes(unit('app', 'test_wake.py')), arg);
    }, {
      'memvane/app/bundle.py': 'def entry_argv(name):\n    return ["python3", "entry/run.py", name]\n',
      'memvane/app/wake.py': wake(arg),
      'memvane/app/tests/unit/test_wake.py': 'import memvane.app.wake\n',
    });
  }
});

test('a test file selects only its runner module and the test-file guards', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/tests/unit/test_store.py'] });
    assert.deepEqual(result.affected, []);
    assert.deepEqual(files(result), [runner('store'), 'tests/structure/static.test.mjs', 'tests/structure/test-timing.test.mjs']);
  });
});

test('a fixture no scanner reads still runs every module of its domain runner', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/tests/fixtures/old_rows.json'] });
    assert.equal(result.scope, 'selected');
    assert.deepEqual(runnersIn(result), [runner('store')]);
    assert.equal(result.tests.find((t) => t.file === runner('store')).allModules, true);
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

test('each full rule widens to every runner module and every test file, and the plan names the file and the rule', () => {
  const contexts = contextNames({ contexts: { kernel: 0, settings: 1, store: 2, ui: 3 } });
  const rules = Object.fromEntries(FULL_RULES.map(([rule]) => [rule.split(':')[0], rule]));
  const cases = [
    ['memvane/kernel/paths.py', rules['shared low layer']],
    ['memvane/settings/config.py', rules['shared low layer']],
    ['entry/run.py', rules['dispatcher table']],
    ['hooks/run-hook', rules['dispatcher table']],
    ['hooks/hooks.json', rules['dispatcher table']],
    ['tests/support/temp.mjs', rules['test harness']],
    ['tests/structure/context-map.json', rules['test harness']],
    ['scripts/development_guard.py', rules['test harness']],
    ['package.json', rules['package or plugin manifest']],
    ['.claude-plugin/plugin.json', rules['package or plugin manifest']],
    ['memvane/__init__.py', rules['package or plugin manifest']],
    ['memvane/newdom/api.py', 'memvane path outside every context of tests/structure/context-map.json'],
    ['odd/thing.txt', 'unclassified path'],
  ];
  for (const [path, rule] of cases) assert.deepEqual(classifyChange(path, contexts), { kind: 'full', path, rule }, path);
  // A kernel test module or a structure test file is no shared layer.
  assert.equal(classifyChange('memvane/kernel/tests/unit/test_paths.py', contexts).kind, 'test');
  assert.equal(classifyChange('tests/structure/static.test.mjs', contexts).kind, 'test');
  withFixture((root) => {
    const all = [...runnerFiles(root), ...nodeTestFiles(root).filter((f) => !f.endsWith('/run.test.mjs'))]
      .filter((f) => !GATED[f]).sort();
    for (const path of ['memvane/kernel/paths.py', 'entry/run.py', 'hooks/run-hook', 'tests/support/case.py', 'package.json']) {
      const result = planFor(root, { files: [path] });
      assert.equal(result.scope, 'full', path);
      assert.deepEqual(result.widen, [{ file: path, rule: classifyChange(path, contextNames(JSON.parse(FIXTURE['tests/structure/context-map.json']))).rule }]);
      assert.deepEqual(files(result), all, path);
      assert.ok(result.tests.every((t) => !t.file.endsWith('/run.test.mjs') || t.allModules), path);
    }
    // The root canary is a test file the full suite runs.
    assert.ok(all.includes('canary.test.mjs'));
    const cli = spawnSync(process.execPath, [join(ROOT, 'scripts/affected_tests.mjs'), '--root', root, '--plan', '--files', 'memvane/settings/config.py'],
      { encoding: 'utf8' });
    assert.equal(cli.status, 0, cli.stderr);
    assert.match(cli.stdout, /^scope: full$/m);
    assert.match(cli.stdout, /^ {2}full: memvane\/settings\/config\.py — shared low layer: every domain builds on it$/m);
  }, { 'canary.test.mjs': '' });
});

test('a test helper no test reaches and a source file the scanner cannot parse widen to the full set', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['tests/e2e/orphan_helper.py'] });
    assert.equal(result.scope, 'full');
    assert.deepEqual(result.widen, [{ file: 'tests/e2e/orphan_helper.py', rule: 'no test reaches or names it' }]);
  }, { 'tests/e2e/orphan_helper.py': 'X = 1\n' });
  withFixture((root) => {
    writeFileSync(join(root, 'memvane/store/latin.py'),
      Buffer.from('# -*- coding: latin-1 -*-\nfrom memvane.wiki.card import api\nX = "\xe9"\n', 'latin1'));
    const scan = scanRefs(root);
    assert.deepEqual(scan.unparsed.map((u) => u.file), ['memvane/store/broken.py']);
    assert.ok(scan.refs['memvane/store/latin.py'].includes('memvane.wiki.card.api'));
    const result = planFor(root, { files: ['memvane/ui/view.py'] });
    assert.equal(result.scope, 'full');
    assert.deepEqual(result.widen, [{ file: 'memvane/store/broken.py', rule: 'the scanner could not parse it (SyntaxError)' }]);
  }, { 'memvane/store/broken.py': 'def (:\n' });
});

// Spelled apart: the scanner reads this file too, and a computed import call in its text would open it.
const LOAD = ['im', 'port'].join('');

test('a dynamic import is resolved only when its argument comes from string literals of its file', () => {
  // The same single call: from the TARGETS table it is resolved, from argv it is not.
  const fromArgv = RUN.replace("target, prefix, pass_argv = TARGETS[sys.argv[1]]\n    module_name, function_name = target.split(':', 1)",
    "module_name, function_name = sys.argv[2].split(':', 1)");
  assert.notEqual(fromArgv, RUN);
  const pyCases = [
    ['entry/run.py', RUN, false],
    ['entry/run.py', fromArgv, true],
    ['memvane/ui/plugins.py', 'import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n', true],
    ['memvane/ui/plugins.py', 'from importlib import import_module as load_module\n\ndef load(name):\n    return load_module(name)\n', true],
    ['memvane/ui/plugins.py', 'import importlib as il\n\ndef load(name):\n    return il.import_module(name=name)\n', true],
    ['memvane/ui/plugins.py', 'def load(name):\n    return __import__(name)\n', true],
    ['memvane/ui/plugins.py', 'import importlib\nNAMES = ("memvane.ui.view",)\n\ndef load():\n    return [importlib.import_module(n) for n in NAMES]\n', false],
    ['memvane/ui/plugins.py', 'import importlib\nNAME = "memvane.ui.view"\n\ndef load():\n    return importlib.import_module(NAME)\n', false],
    ['hooks/lib/load.mjs', `export const load = (name) => ${LOAD}(name);\n`, true],
    ['hooks/lib/load.mjs', `export const load = () => ${LOAD}('./view.mjs');\n`, false],
    ['hooks/lib/load.mjs', `// ${LOAD}(name) in a comment loads nothing\nexport const x = 1;\n`, false],
  ];
  for (const [file, text, open] of pyCases) {
    withFixture((root) => {
      assert.equal(file in scanRefs(root).dynamic, open, `${file}: ${text}`);
    }, { [file]: text });
  }
});

test('an unresolved dynamic import runs, for a product change of its language, only the units that reach it', () => {
  withFixture((root) => {
    const store = planFor(root, { files: ['memvane/store/view.py'] });
    assert.deepEqual(modulesOf(store, 'ui'), [unit('ui', 'test_plugins.py')]);
    assert.match(reasonOf(store, runner('ui')), /unresolved dynamic import of memvane\/ui\/plugins\.py/);
    // The setup command and the store runner as before; nothing else of the product opens up.
    assert.deepEqual(runnersIn(store), [runner('app'), runner('recall'), runner('store'), runner('ui'), runner('wiki/card')]);
    // A document change runs none of it.
    assert.deepEqual(runnersIn(planFor(root, { files: ['docs/guide.md'] })), []);
  }, {
    'memvane/ui/plugins.py': 'import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n',
    'memvane/ui/tests/unit/test_plugins.py': 'import memvane.ui.plugins\n',
  });
  // An argv-derived import in entry/run.py opens the units that run it.
  withFixture((root) => {
    const store = planFor(root, { files: ['memvane/store/view.py'] });
    assert.ok(modulesOf(store, 'ui').includes(unit('ui', 'test_cli.py')));
  }, { 'entry/run.py': RUN.replace("TARGETS[sys.argv[1]]", "TARGETS[sys.argv[1]]\n    target = sys.argv[2]") });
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
  // A `passed` guard result from a process that then fails or dies is a failure with that code.
  assert.deepEqual(judgeBatch({ code: 3, result: { status: 'passed' } }, tests, rows),
    { status: 'failed', reason: 'guard passed, then exit 3', code: 3 });
  assert.deepEqual(judgeBatch({ code: null, signal: 'SIGTERM', result: { status: 'passed' } }, tests, rows),
    { status: 'failed', reason: 'guard passed, then signal SIGTERM', code: 1 });
});

test('a step whose guard passed but whose command failed fails the run with its code; --fail-fast stops there', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-plan-'));
  const marks = join(dir, 'marks');
  // Each step records that it ran, prints a passed guard result and exits with the code its script names.
  const fake = join(dir, 'step.sh');
  writeFileSync(fake, `echo "$1" >> '${marks}'\necho '{"guardResult":1,"status":"passed"}'\nexit "$2"\n`);
  const step = (script) => ['sh', [fake, script, script === 'fails' ? '3' : '0']];
  const result = {
    tests: [],
    batches: [{ script: 'fails', files: ['a.test.mjs'], seconds: 1 }, { script: 'ok', files: ['b.test.mjs'], seconds: 1 }],
    commands: [],
  };
  const run = async (failFast) => {
    rmSync(marks, { force: true });
    let output = '';
    const code = await runPlan(dir, result, { failFast, step, log: (text) => { output += text; } });
    assert.match(output, /1\. failed \(guard passed, then exit 3\) exit 3/);
    return { code, ran: readFileSync(marks, 'utf8').split('\n').filter(Boolean) };
  };
  try {
    assert.deepEqual(await run(false), { code: 3, ran: ['fails', 'ok'] });
    assert.deepEqual(await run(true), { code: 3, ran: ['fails'] });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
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

test('a runner starts only the modules MEMVANE_TEST_MODULES selects for its domain', () => {
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-select-'));
  try {
    const path = join(dir, 'modules.json');
    writeFileSync(path, JSON.stringify({ store: ['memvane/store/tests/unit/test_a.py'] }));
    const store = moduleFilter('store', path);
    assert.equal(store('memvane/store/tests/unit/test_a.py'), true);
    assert.equal(store('memvane/store/tests/unit/test_b.py'), false);
    // A domain the selection does not name, or no selection, runs every module.
    assert.equal(moduleFilter('ui', path)('memvane/ui/tests/unit/test_x.py'), true);
    assert.equal(moduleFilter('store', '')('memvane/store/tests/unit/test_b.py'), true);
    assert.deepEqual(moduleSelection([
      { file: runner('store'), modules: ['memvane/store/tests/unit/test_a.py'] }, { file: 'tests/e2e/x.test.mjs', modules: [] },
    ]), { store: ['memvane/store/tests/unit/test_a.py'] });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('an inherited part filter runs no module; the batch environment drops it, runs the selected modules and each records a pass', () => {
  const file = runner('vectorcache');
  const modules = runnerModules(file, ROOT);
  assert.ok(modules.length > 1);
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
    delete base.MEMVANE_TEST_MODULES;
    const inheritedRows = join(dir, 'inherited.jsonl');
    const inherited = { ...focusedEnv(base, inheritedRows), MEMVANE_TEST_PART: '5/5' };
    assert.deepEqual(missingModules([{ modules }], run(inherited, inheritedRows)), modules);
    const selection = join(dir, 'modules.json');
    writeFileSync(selection, JSON.stringify({ vectorcache: [modules[0]] }));
    const cleanRows = join(dir, 'clean.jsonl');
    const clean = focusedEnv({ ...base, MEMVANE_TEST_PART: '5/5', MEMVANE_SCALE_TESTS: '1' }, cleanRows, selection);
    assert.equal(clean.MEMVANE_TEST_PART, undefined);
    const rows = run(clean, cleanRows);
    assert.deepEqual(missingModules([{ modules: [modules[0]] }], rows), []);
    assert.deepEqual(missingModules([{ modules: modules.slice(1) }], rows), modules.slice(1));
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
    assert.equal(commitInputProblem(commit.input), 'tracked changes are not committed');
    assert.equal(commitInputProblem(worktree.input), null);
    assert.throws(() => parseArgs(['--files', '']), /at least one path/);
    assert.throws(() => parseArgs(['--mode', 'head']), /worktree or commit/);
    assert.throws(() => parseArgs(['--files', 'a.py', '--mode', 'commit']), /--files and --mode commit exclude each other/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('commit mode refuses any path on disk that HEAD does not hold: untracked, ignored, an empty directory', () => {
  withFixture((root) => {
    const git = (...args) => {
      const r = spawnSync('git', ['-C', root, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args], { encoding: 'utf8' });
      assert.equal(r.status, 0, r.stderr);
    };
    const cli = (...args) => spawnSync(process.execPath, [join(ROOT, 'scripts/affected_tests.mjs'), '--root', root, '--base', 'main', ...args],
      { encoding: 'utf8' });
    git('init', '-q', '-b', 'main');
    git('add', '.');
    git('commit', '-q', '-m', 'base');
    git('checkout', '-q', '-b', 'feature');
    writeFileSync(join(root, 'memvane/store/view.py'), 'X = 2\n');
    git('commit', '-q', '-am', 'change');
    // Derived directories are no input.
    mkdirSync(join(root, 'memvane/store/__pycache__'));
    writeFileSync(join(root, 'memvane/store/__pycache__/view.cpython-39.pyc'), '');
    assert.deepEqual(planFor(root, { base: 'main', mode: 'commit' }).input.stray, []);
    const stray = [
      // An untracked test module next to the commit: the runner would run it although HEAD has no such file.
      ['memvane/store/tests/unit/test_extra.py', 'X = 1\n'],
      // An ignored file a guard walks.
      ['.DS_Store', '', '.DS_Store\n'],
      // An empty skill directory counts as a skill for the skill guard.
      ['skills/example/', null],
      ['notes.txt', 'a root file outside the checked trees\n'],
    ];
    for (const [path, text, ignore] of stray) {
      if (ignore) {
        writeFileSync(join(root, '.gitignore'), ignore);
        git('add', '.gitignore');
        git('commit', '-q', '-m', 'ignore');
      }
      if (text === null) mkdirSync(join(root, path), { recursive: true });
      else writeFileSync(join(root, path), text);
      const found = planFor(root, { base: 'main', mode: 'commit' });
      assert.deepEqual(found.input.stray, [path], path);
      for (const args of [['--plan', '--mode', 'commit'], ['--mode', 'commit']]) {
        const refused = cli(...args);
        assert.equal(refused.status, 2, refused.stdout + refused.stderr);
        assert.match(refused.stderr, /paths on disk that HEAD does not hold: /);
        assert.ok(refused.stderr.includes(path), refused.stderr);
      }
      rmSync(join(root, path), { recursive: true, force: true });
    }
    const clean = planFor(root, { base: 'main', mode: 'commit' });
    assert.equal(commitInputProblem(clean.input), null);
    assert.deepEqual(modulesOf(clean, 'store'), [unit('store', 'test_store.py')]);
    assert.equal(cli('--plan', '--mode', 'commit').status, 0);
    writeFileSync(join(root, 'memvane/store/view.py'), 'X = 3\n');
    const dirty = cli('--plan', '--mode', 'commit');
    assert.equal(dirty.status, 2);
    assert.match(dirty.stderr, /tracked changes are not committed/);
    assert.equal(cli('--plan', '--mode', 'commit', '--files', 'memvane/store/view.py').status, 2);
  });
});

test('the full set is Node discovery as the full suite runs it', () => {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'memvane-affected-discovery-')));
  const marks = join(dir, 'marks');
  const esm = `import { appendFileSync } from 'node:fs';\nimport { fileURLToPath } from 'node:url';\nappendFileSync(process.env.MARKS, fileURLToPath(import.meta.url) + '\\n');\n`;
  const cjs = "require('node:fs').appendFileSync(process.env.MARKS, __filename + '\\n');\n";
  const names = ['a.test.mjs', 'b-test.js', 'c_test.cjs', 'test-d.mjs', 'test.mjs', 'test/e.mjs', 'sub/test/f.cjs', 'g.spec.mjs',
    'plain.mjs', 'node_modules/x.test.mjs', '.hidden/y.test.mjs', 'h.test.py'];
  try {
    for (const name of names) {
      mkdirSync(dirname(join(dir, name)), { recursive: true });
      writeFileSync(join(dir, name), /\.(c?js)$/.test(name) ? cjs : esm);
    }
    const env = { ...process.env, MARKS: marks };
    delete env.NODE_TEST_CONTEXT;
    const r = spawnSync(process.execPath, ['--test'], { cwd: dir, env, encoding: 'utf8', timeout: 120000 });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const ran = readFileSync(marks, 'utf8').split('\n').filter(Boolean).map((p) => p.slice(dir.length + 1)).sort();
    assert.deepEqual(nodeTestFiles(dir), ran);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
  // In this repository Node's discovery is the runners and the standalone files of the parts.
  assert.deepEqual(nodeTestFiles(ROOT), [...runnerFiles(ROOT), ...standaloneTestFiles(ROOT)].sort());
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

test('the real repository: fixtures, documents, scripts and guard inputs select the tests that read them', () => {
  const cases = [
    ['memvane/learning/tests/fixtures/default_renewal_1_0_16.py.txt', runner('learning')],
    ['docs/settings.md', 'tests/docs/cost-budget-docs.test.mjs'],
    ['docs/privacy.md', 'tests/oss-launch-readiness.test.mjs'],
    ['docs/dev/learning-state.md', 'tests/structure/learning-state.test.mjs'],
    ['docs/dev/contexts/working-rules.md', 'tests/manual-skills.test.mjs'],
    ['skills/logs/scripts/logs.py', runner('diagnostics')],
    ['scripts/render_learning_state.py', 'tests/structure/learning-state.test.mjs'],
    // tests/manual-skills.test.mjs reads AGENTS.md and CLAUDE.md and lists the skills/ directories.
    ['AGENTS.md', 'tests/manual-skills.test.mjs'],
    ['CLAUDE.md', 'tests/manual-skills.test.mjs'],
    ['skills/example/SKILL.md', 'tests/manual-skills.test.mjs'],
    // learning-state greps every .py and .mjs file outside a tests directory.
    ['scripts/affected_refs.py', 'tests/structure/learning-state.test.mjs'],
    ['memvane/ui/lifecycle.py', 'tests/structure/learning-state.test.mjs'],
    // tests/support/support.test.mjs runs both scripts.
    ['scripts/test_durations.py', 'tests/support/support.test.mjs'],
    ['scripts/test_flaky_report.py', 'tests/support/support.test.mjs'],
    // Each guard runs for the paths its own file filter reads.
    ['scripts/code_quality.mjs', 'tests/structure/static.test.mjs'],
    ['tests/e2e/checkout-cache.test.mjs', 'tests/structure/test-timing.test.mjs'],
    ['docs/dev/contexts/working-rules.md', 'tests/structure/release-smoke.test.mjs'],
  ];
  for (const [changed, expected] of cases) {
    const result = realPlan([changed]);
    assert.equal(result.scope, 'selected', `${changed}: ${JSON.stringify(result.widen)}`);
    assert.ok(files(result).includes(expected), `${changed} -> ${expected}`);
  }
  // A link target that disappears runs the link check.
  const deleted = realPlan(['memvane/learning/wiki_card_budget.py'], { exists: () => false });
  assert.ok(files(deleted).includes('tests/structure/doc-links.test.mjs'));
  // tests/support/wiki_trust.mjs runs Python that imports wiki/card; its users run for a wiki/card change.
  const { scan } = realInputs();
  assert.ok(!HARNESS.includes('tests/support/wiki_trust.mjs'));
  assert.ok(scan.refs['tests/support/wiki_trust.mjs'].includes('memvane.wiki.card'));
  // Root file names count in scripts and repository tests, not in memvane/ Python that names them for user projects.
  assert.ok(scan.refs['tests/manual-skills.test.mjs'].includes('AGENTS.md'));
  assert.ok(!scan.refs['memvane/learning/tests/integration/test_teacher_isolation_121.py'].includes('AGENTS.md'));
  // The maintenance list holds only files no test names (this test reaches them through the planner's own list).
  for (const file of Object.keys(MAINTENANCE)) {
    const result = realPlan([file]);
    const readers = result.tests.filter((t) => /^(names|contains) /.test(t.reason) && t.file !== 'tests/structure/affected-tests.test.mjs');
    assert.deepEqual(readers.map((t) => t.file), [], file);
    assert.equal(result.scope, 'selected', file);
  }
  assert.deepEqual(realPlan(['scripts/test_durations.py']).notes, []);
});

test('the real repository: entry/run.py resolves its import from TARGETS, and the session-start dashboard is a detached launch', () => {
  const { scan } = realInputs();
  assert.ok(!('entry/run.py' in scan.dynamic));
  assert.ok(scan.targets.ui.refs.length > 0);
  assert.equal(scan.targets.ui.module, 'memvane.ui.cli');
  // host_response starts `entry/run.py ui` detached for the dashboard: the hook-serve command does not run ui.
  assert.ok(!(scan.executed['memvane/host/host_response.py']?.commands || []).includes('ui'));
  // Every unresolved dynamic import is one this test knows: a test that loads names from data, the import
  // check of every module, and the embedding worker that loads an npm package from its configuration.
  assert.deepEqual(Object.keys(scan.dynamic).sort(), [
    'memvane/learning/tests/unit/test_state_model.py', 'memvane/provider/adapters/laya_local_embed_worker.mjs', 'tests/structure/import_all.py',
  ]);
});

test('every product Python module of the repository belongs to a domain, and the scanner reads every source file', () => {
  const { scan, contextMap } = realInputs();
  const contexts = contextNames(contextMap);
  const bases = new Set(['memvane/__init__.py', 'memvane/wiki/__init__.py']);
  const unowned = Object.keys(scan.refs)
    .filter((f) => f.startsWith('memvane/') && f.endsWith('.py') && !bases.has(f))
    .filter((f) => !['product', 'test', 'full'].includes(classifyChange(f, contexts).kind));
  assert.deepEqual(unowned, []);
  assert.deepEqual(scan.unparsed, []);
  // The scanner's file list is every tracked source file of the trees it reads.
  const tracked = spawnSync('git', ['-C', ROOT, 'ls-files', '-z', '--', 'memvane', 'entry', 'hermes_adapter', 'hooks', 'skills', 'scripts', 'tests'],
    { encoding: 'utf8' }).stdout.split('\0').filter((f) => /\.(py|mjs|js|sh)$/.test(f) && !f.includes('/node_modules/'));
  assert.ok(tracked.length > 500);
  assert.deepEqual(tracked.filter((f) => !(f in scan.refs)), []);
  for (const file of Object.keys(MAINTENANCE)) assert.ok(existsSync(join(ROOT, file)), `stale MAINTENANCE entry ${file}`);
});

test('the real repository: a leaf change selects its own modules and the modules that run its command, not the suite', () => {
  const { runners, standalone } = realInputs();
  const ui = realPlan(['memvane/ui/lifecycle.py']);
  assert.equal(ui.scope, 'selected');
  assert.ok(runnersIn(ui).includes(runner('ui')));
  // Another runner runs for the ui command (or the entry module that dispatches it), with only those modules.
  for (const t of ui.tests.filter((x) => x.file.endsWith('/run.test.mjs') && x.file !== runner('ui'))) {
    assert.match(t.reason, /^(runs entry\/run\.py ui|reaches affected entry\/run\.py)/, `${t.file}: ${t.reason}`);
    assert.equal(t.allModules, false, t.file);
  }
  for (const lower of ['kernel', 'store', 'recall', 'wiki/card', 'app']) assert.ok(!runnersIn(ui).includes(runner(lower)), lower);
  assert.ok(runnersIn(ui).length < runners.length / 3, runnersIn(ui).join(' '));
  // A module of app that nothing runs or imports selects only what reaches it.
  assert.ok(runnersIn(realPlan(['memvane/app/api.py'])).length <= 2);
  // A shared low layer runs everything.
  assert.equal(realPlan(['memvane/kernel/memvane_paths.py']).scope, 'full');
  assert.deepEqual(runnersIn(realPlan(['docs/architecture.md'])), []);
  for (const [file] of REPO_GUARDS) assert.ok(standalone.includes(file), file);
  for (const file of Object.keys(GATED)) assert.ok(standalone.includes(file), file);
});
