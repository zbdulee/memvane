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
  FILL, FOCUSED_SECONDS, FULL_RULES, GATED, HARNESS, HELPER_ARGV_NOTE, LONG_SECONDS, MAINTENANCE, REPO_GUARDS, SYSTEM_PYTHON_FACTOR,
  changedFiles, classifyChange,
  commitInputProblem, contextNames, focusedEnv, judgeBatch, lastGuardResult, missingModules, moduleSelection,
  nodeTestFiles, packBatches, parseArgs, plan, planErrors, planFor, runCommand, runPlan, runnerModules, scanRefs,
} from '../../scripts/affected_tests.mjs';
import { moduleDomain, runnerFiles, standaloneTestFiles } from '../support/parts.mjs';
import { moduleFilter } from '../support/runner.mjs';
import { removeTemp } from '../support/temp.mjs';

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
  'ui/dist/index.html': '<html></html>\n',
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
    removeTemp(root);
  }
}

const runner = (domain) => `memvane/${domain}/tests/run.test.mjs`;
const files = (result) => result.tests.map((t) => t.file).sort();
const runnersIn = (result) => result.tests.filter((t) => t.runner).map((t) => t.file).sort();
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
  // An argv constant of the module that the launching function names runs too.
  const constant = 'import subprocess\nARGV = ["python3", "entry/run.py", "ui"]\nHOOKS = ["entry/run.py", "setup"]\n\ndef go():\n    subprocess.run(ARGV)\n';
  // One scope runs a written-out command, another an argv it computes: the second may run any command.
  const mixed = 'import subprocess\n\ndef setup():\n    subprocess.run(["python3", "entry/run.py", "setup"])\n\n'
    + 'def go(command):\n    subprocess.run(["python3", "entry/run.py", command])\n';
  for (const [text, runs] of [...cases.map(([call, r]) => [launch(call), r]), [constant, true], [mixed, true]]) {
    withFixture((root) => {
      const result = planFor(root, { files: ['memvane/ui/view.py'] });
      assert.equal(result.affected.includes('memvane/app/setup_entry.py'), runs, text);
      assert.equal(modulesOf(result, 'app').includes(unit('app', 'test_setup.py')), runs, text);
      // The process edges stop at what the file writes out; the plan says so.
      assert.deepEqual(result.notes, [HELPER_ARGV_NOTE]);
    }, {
      'memvane/app/notify.py': text,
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
      assert.deepEqual(scan.executed['memvane/app/constant.py'], { refs: ['entry/run.py'], commands: ['ui'] });
      // A store change reaches the setup command only: the wake module runs it only when its command is computed.
      const store = planFor(root, { files: ['memvane/store/view.py'] });
      assert.equal(modulesOf(store, 'app').includes(unit('app', 'test_wake.py')), unknown, arg);
      const ui = planFor(root, { files: ['memvane/ui/view.py'] });
      assert.ok(modulesOf(ui, 'app').includes(unit('app', 'test_wake.py')), arg);
    }, {
      'memvane/app/bundle.py': 'def entry_argv(name):\n    return ["python3", "entry/run.py", name]\n',
      'memvane/app/wake.py': wake(arg),
      'memvane/app/tests/unit/test_wake.py': 'import memvane.app.wake\n',
      // The setup constant is a record: the launching function does not name it.
      'memvane/app/constant.py': 'import subprocess\nARGV = ["python3", "entry/run.py", "ui"]\nHOOKS = ["entry/run.py", "setup"]\n\ndef go():\n    subprocess.run(ARGV)\n',
    });
  }
});

test('a standalone test named run.test.mjs is a standalone test, not a domain runner', () => {
  withFixture((root) => {
    const file = 'tests/e2e/run.test.mjs';
    assert.ok(!runnerFiles(root).includes(file));
    for (const changed of [file, 'memvane/ui/view.py']) {
      const result = planFor(root, { files: [changed] });
      assert.equal(result.scope, 'selected', changed);
      const t = result.tests.find((x) => x.file === file);
      assert.ok(t, `${changed} selects ${file}`);
      assert.deepEqual([t.runner, t.modules], [undefined, []]);
      assert.ok(!(t.file.split('/')[1] in moduleSelection(result.tests)));
    }
    assert.match(reasonOf(planFor(root, { files: [file] }), file), /^contains tests\/e2e\/run\.test\.mjs/);
  }, { 'tests/e2e/run.test.mjs': "spawnSync('bash', [join(ROOT, 'hooks', 'run-hook')]);\n" });
});

test('split domain runners select their own tier and keep separate focused budgets', () => {
  const wikiRunner = 'memvane/ui/tests/run-wiki.test.mjs';
  const wikiModule = 'memvane/ui/tests/wiki/test_view.py';
  const unreadFixture = 'memvane/ui/tests/integration/unread.json';
  withFixture((root) => {
    assert.ok(runnerFiles(root).includes(wikiRunner));
    assert.ok(!standaloneTestFiles(root).includes(wikiRunner));
    const leaf = planFor(root, { files: [wikiModule] });
    assert.deepEqual(leaf.tests.filter((t) => t.runner).map((t) => [t.file, t.modules]),
      [[wikiRunner, [wikiModule]]]);
    const product = planFor(root, { files: ['memvane/ui/view.py'] });
    assert.deepEqual(product.errors, []);
    assert.deepEqual(moduleSelection(product.tests).ui, [unit('ui', 'test_cli.py'), unit('ui', 'test_view.py'), wikiModule]);
    const uiBatches = product.batches.filter((batch) => batch.files.includes(wikiRunner) || batch.files.includes(runner('ui')));
    assert.equal(uiBatches.length, 2);
    const fixture = planFor(root, { files: [unreadFixture] });
    assert.equal(fixture.scope, 'selected');
    assert.deepEqual(fixture.tests.filter((t) => t.runner).map((t) => [t.file, t.modules, t.allModules]), [
      [wikiRunner, [wikiModule], true],
      [runner('ui'), [unit('ui', 'test_cli.py'), unit('ui', 'test_view.py')], true],
    ]);
  }, {
    [wikiRunner]: "runDomain({ domain: 'ui', tiers: ['wiki'] });\n",
    [wikiModule]: 'import memvane.ui.view\n',
    [unreadFixture]: '{}\n',
  });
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

test('vendored pathspec selects the settings impact without widening the plan', () => {
  const path = 'memvane/_vendor/pathspec/gitignore.py';
  assert.deepEqual(classifyChange(path, ['settings']), {kind: 'product', path, domain: 'settings'});
  const result = realPlan([path]);
  assert.equal(result.scope, 'selected');
  assert.ok(files(result).includes(runner('settings')));
  assert.equal(classifyChange('tests/structure/context-map.json', ['settings']).kind, 'full');
  assert.equal(classifyChange('tests/structure/affected-tests.test.mjs', ['settings']).kind, 'test');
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
    ['package.json', rules['package, plugin manifest or CI runner']],
    ['.claude-plugin/plugin.json', rules['package, plugin manifest or CI runner']],
    ['memvane/__init__.py', rules['package, plugin manifest or CI runner']],
    ['.github/workflows/test.yml', rules['package, plugin manifest or CI runner']],
    ['memvane/newdom/api.py', 'memvane path outside every context of tests/structure/context-map.json'],
    ['odd/thing.txt', 'unclassified path'],
  ];
  for (const [path, rule] of cases) assert.deepEqual(classifyChange(path, contexts), { kind: 'full', path, rule }, path);
  // A kernel test module or a structure test file is no shared layer, a test file of tests/support/ no
  // harness, a document of a rule's directory no code, and a workflow other than CI's a tool.
  assert.equal(classifyChange('memvane/kernel/tests/unit/test_paths.py', contexts).kind, 'test');
  assert.equal(classifyChange('tests/structure/static.test.mjs', contexts).kind, 'test');
  assert.equal(classifyChange('tests/support/support.test.mjs', contexts).kind, 'test');
  for (const path of ['memvane/kernel/README.md', 'memvane/settings/README.md', 'tests/support/README.md', 'hooks/README.md',
    'tests/structure/README.md', 'tests/e2e/README.md']) {
    assert.equal(classifyChange(path, contexts).kind, 'docs', path);
  }
  // The document guard reads every tracked document, a domain test directory's (kind test) included.
  const docLinks = REPO_GUARDS.find(([file]) => file === 'tests/structure/doc-links.test.mjs')[1];
  for (const path of ['memvane/store/tests/README.md', 'tests/structure/README.md', 'memvane/wiki/card/rules/default.md']) {
    assert.ok(docLinks({ ...classifyChange(path, contexts), path }), path);
  }
  assert.ok(!docLinks({ kind: 'none', path: '.memvane/wiki/a.md' }));
  assert.equal(classifyChange('.github/ISSUE_TEMPLATE/bug.yml', contexts).kind, 'tool');
  // Every file of docs/ is a document, a diagram source or a mockup page too.
  for (const path of ['docs/architecture/dependency-graph.mmd', 'docs/mockups/local-web-ui-prototype.html']) {
    assert.equal(classifyChange(path, contexts).kind, 'docs', path);
  }
  withFixture((root) => {
    const all = nodeTestFiles(root).filter((f) => !GATED[f]).sort();
    for (const path of ['memvane/kernel/paths.py', 'entry/run.py', 'hooks/run-hook', 'tests/support/case.py', 'package.json']) {
      const result = planFor(root, { files: [path] });
      assert.equal(result.scope, 'full', path);
      assert.deepEqual(result.widen, [{ file: path, rule: classifyChange(path, contextNames(JSON.parse(FIXTURE['tests/structure/context-map.json']))).rule }]);
      assert.deepEqual(files(result), all, path);
      assert.ok(result.tests.every((t) => !t.runner || t.allModules), path);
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

test('a path division names its whole path, and a document seeds only a reader of its own path or its document directory', () => {
  const paths = ['from pathlib import Path', 'ROOT = Path(__file__).resolve().parents[2]', '',
    'def served():', "    return (ROOT / 'memvane' / 'ui' / 'server.py').is_file()", '',
    'def rule(name):', "    return (ROOT / 'memvane' / 'store' / 'rules' / name).read_text()", ''].join('\n');
  withFixture((root) => {
    const refs = scanRefs(root).refs['memvane/ui/paths.py'];
    // The directory on the way to server.py is no ref; a directory joined with a computed name is.
    assert.ok(refs.includes('memvane/ui/server.py'));
    assert.ok(!refs.includes('memvane/ui'));
    assert.ok(refs.includes('memvane/store/rules'));
    // A README of the code directory memvane/ui, which loader.py joins a computed name to: no product file reads it.
    assert.ok(scanRefs(root).refs['memvane/store/loader.py'].includes('memvane/ui'));
    const readme = planFor(root, { files: ['memvane/ui/README.md'] }).affected;
    assert.ok(!readme.includes('memvane/ui/paths.py') && !readme.includes('memvane/store/loader.py'));
    // A document of the document directory memvane/store/rules: its reader is affected.
    assert.ok(planFor(root, { files: ['memvane/store/rules/default.md'] }).affected.includes('memvane/ui/paths.py'));
  }, { 'memvane/ui/paths.py': paths, 'memvane/ui/README.md': '# ui\n', 'memvane/store/rules/default.md': '# rule\n',
    'memvane/store/loader.py': "from pathlib import Path\n\ndef module(name):\n    return Path(__file__).parents[2] / 'memvane' / 'ui' / name\n" });
});

// Spelled apart: the scanner reads this file too, and a computed import call in its text would open it.
const LOAD = ['im', 'port'].join('');

test('an import is unresolved unless its argument is a literal at the call site, judged by the call alone', () => {
  const pyCases = [
    ['memvane/ui/plugins.py', 'import importlib\n\ndef load():\n    return importlib.import_module("memvane.ui.view")\n', false],
    ['memvane/ui/plugins.py', 'import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n', true],
    ['memvane/ui/plugins.py', 'from importlib import import_module as load_module\n\ndef load(name):\n    return load_module(name)\n', true],
    ['memvane/ui/plugins.py', 'import importlib as il\n\ndef load(name):\n    return il.import_module(name=name)\n', true],
    ['memvane/ui/plugins.py', 'def load(name):\n    return __import__(name)\n', true],
    // No argument tracing: a constant, a literal table or a table updated from argv are all unresolved.
    ['memvane/ui/plugins.py', 'import importlib\nNAME = "memvane.ui.view"\n\ndef load():\n    return importlib.import_module(NAME)\n', true],
    ['memvane/ui/plugins.py', 'import importlib\nNAMES = ("memvane.ui.view",)\n\ndef load():\n    return [importlib.import_module(n) for n in NAMES]\n', true],
    ['memvane/ui/plugins.py', 'import importlib, sys\nnames = {"key": "memvane.ui.view"}\n\ndef load():\n    names["key"] = sys.argv[2]\n'
      + '    return importlib.import_module(names["key"])\n', true],
    ['hooks/lib/load.mjs', `export const load = (name) => ${LOAD}(name);\n`, true],
    ['hooks/lib/load.mjs', `export const load = () => ${LOAD}('./view.mjs');\n`, false],
    ['hooks/lib/load.mjs', `// ${LOAD}(name) in a comment loads nothing\nexport const x = 1;\n`, false],
  ];
  for (const [file, text, open] of pyCases) {
    withFixture((root) => {
      assert.equal(Boolean(scanRefs(root).unresolved[file]?.import), open, `${file}: ${text}`);
    }, { [file]: text });
  }
});

test('an unresolved import runs, for a product change of its language, only the tests that import, name or run its file', () => {
  withFixture((root) => {
    const store = planFor(root, { files: ['memvane/store/view.py'] });
    // test_cli runs the ui command, whose target module holds an unresolved import too.
    assert.deepEqual(modulesOf(store, 'ui'), [unit('ui', 'test_cli.py'), unit('ui', 'test_plugins.py')]);
    assert.match(reasonOf(store, runner('ui')), /^runs entry\/run\.py ui, which reaches the unresolved call of memvane\/ui\/cli\.py/);
    // A test of a module that imports the open file is not its direct consumer.
    assert.ok(!modulesOf(store, 'ui').includes(unit('ui', 'test_loader.py')));
    // A test that runs a command whose target holds an unresolved import, through an entry wrapper only.
    assert.deepEqual(modulesOf(store, 'app'), [unit('app', 'test_setup.py'), unit('app', 'test_wrap.py')]);
    assert.match(reasonOf(store, runner('app')), /^runs entry\/run\.py setup/);
    // A document or a JavaScript change opens no Python import.
    assert.deepEqual(runnersIn(planFor(root, { files: ['docs/guide.md'] })), []);
    assert.ok(!runnersIn(planFor(root, { files: ['skills/query/scripts/view.mjs'] })).includes(runner('ui')));
  }, {
    'memvane/ui/plugins.py': 'import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n',
    'memvane/ui/loader.py': 'from memvane.ui import plugins\n',
    'memvane/ui/tests/unit/test_plugins.py': 'import memvane.ui.plugins\n',
    'memvane/ui/tests/unit/test_loader.py': 'import memvane.ui.loader\n',
    'memvane/ui/cli.py': 'import importlib, sys\n\ndef main():\n    from memvane.ui import view\n    importlib.import_module(sys.argv[2])\n',
    'memvane/app/bundle.py': 'def entry_argv(name, *args):\n    return ["python3", "entry/run.py", name, *args]\n',
    'memvane/app/tests/unit/test_wrap.py': 'import subprocess\nfrom memvane.app.bundle import entry_argv\nsubprocess.run(entry_argv("ui", "x"))\n',
    'skills/query/scripts/view.mjs': 'export const x = 1;\n',
  });
  // entry/run.py's import reads TARGETS: the command nodes model it, and a change to it runs everything.
  withFixture((root) => {
    assert.ok(scanRefs(root).unresolved['entry/run.py'].import.length > 0);
    assert.ok(!modulesOf(planFor(root, { files: ['memvane/store/view.py'] }), 'ui').includes(unit('ui', 'test_cli.py')));
    assert.equal(planFor(root, { files: ['entry/run.py'] }).scope, 'full');
  });
});

test('batches follow recorded durations: above 900 s runs alone on the long limit, between the fill and 900 s alone on the focused one', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    // recall (1,000 s) is above 900 s; store (500 s) is a runner whose system Python estimate passes the fill.
    assert.deepEqual(result.batches.filter((b) => b.script === 'test:focused:long').map((b) => b.files),
      [[runner('recall')], [runner('store')]]);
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

test('a domain runner whose system Python estimate passes the fill runs alone on the long limit', () => {
  // Recorded seconds times SYSTEM_PYTHON_FACTOR against FILL x 900 s: 360 s stays on the focused
  // limit, 361 s moves to the long one. A standalone file of the same seconds keeps the 900 s rule.
  const edge = FOCUSED_SECONDS * FILL / SYSTEM_PYTHON_FACTOR;
  assert.equal(edge, 360);
  const domainRunner = (name, seconds) => ({ file: `memvane/${name}/tests/run.test.mjs`, seconds, runner: true });
  const packed = packBatches([
    domainRunner('under', edge), domainRunner('over', edge + 1), domainRunner('small', 10),
    { file: 'tests/standalone.test.mjs', seconds: edge + 1 },
  ]);
  assert.deepEqual(packed.map((b) => [b.script, b.files]), [
    ['test:focused:long', ['memvane/over/tests/run.test.mjs']],
    ['test:focused', ['tests/standalone.test.mjs', 'memvane/small/tests/run.test.mjs']],
    ['test:focused', ['memvane/under/tests/run.test.mjs']],
  ]);
  // A runner on the edge still shares a focused batch with other files.
  const shared = packBatches([domainRunner('under', edge), { file: 'tests/other.test.mjs', seconds: 300 }]);
  assert.deepEqual(shared.map((b) => [b.script, b.files]),
    [['test:focused', ['memvane/under/tests/run.test.mjs', 'tests/other.test.mjs']]]);
  // The real wiki/compile split: the receipts and cells runners run alone on the long limit, the
  // rest follows the same rule, and each one's estimate stays inside 70% of the long limit.
  const result = realPlan(['memvane/wiki/compile/wiki_compile_worker.py']);
  const compile = result.tests.filter((t) => t.runner && t.file.startsWith('memvane/wiki/compile/tests/run'));
  assert.deepEqual(compile.map((t) => t.file).sort(), ['memvane/wiki/compile/tests/run-cells.test.mjs',
    'memvane/wiki/compile/tests/run-receipts.test.mjs', 'memvane/wiki/compile/tests/run.test.mjs']);
  const batchOf = (file) => result.batches.find((b) => b.files.includes(file));
  for (const file of ['memvane/wiki/compile/tests/run-cells.test.mjs', 'memvane/wiki/compile/tests/run-receipts.test.mjs']) {
    assert.deepEqual([batchOf(file).script, batchOf(file).files], ['test:focused:long', [file]]);
  }
  for (const t of compile) {
    const alone = t.seconds * SYSTEM_PYTHON_FACTOR > FOCUSED_SECONDS * FILL;
    assert.equal(batchOf(t.file).script, alone ? 'test:focused:long' : 'test:focused', t.file);
    assert.ok(t.seconds * SYSTEM_PYTHON_FACTOR <= LONG_SECONDS * 0.7, `${t.file} ${t.seconds}`);
  }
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
    // Commit mode checks before each step that the working tree still stands for HEAD.
    rmSync(marks, { force: true });
    let checks = 0;
    let output = '';
    const code = await runPlan(dir, result, { step, log: (text) => { output += text; }, recheck: () => (++checks > 1 ? 'HEAD moved since the plan' : null) });
    assert.equal(code, 2);
    assert.deepEqual(readFileSync(marks, 'utf8').split('\n').filter(Boolean), ['fails']);
    assert.match(output, /no longer stands for HEAD before step 2: HEAD moved since the plan/);
    // A busy guard's retry checks again: the working tree may have moved during the wait.
    const busy = join(dir, 'busy.sh');
    writeFileSync(busy, `echo x >> '${marks}'\necho '{"guardResult":1,"status":"refused","reason":"development_job_busy"}'\nexit 75\n`);
    rmSync(marks, { force: true });
    checks = 0;
    output = '';
    const waited = await runPlan(dir, { tests: [], batches: [result.batches[1]], commands: [] }, { step: () => ['sh', [busy]],
      log: (text) => { output += text; }, busyWait: async () => {}, recheck: () => (++checks > 1 ? 'HEAD moved during the wait' : null) });
    assert.equal(waited, 2);
    assert.deepEqual(readFileSync(marks, 'utf8').split('\n').filter(Boolean), ['x']);
    assert.match(output, /1\. stale \(the working tree no longer stands for HEAD: HEAD moved during the wait\) exit 2/);
  } finally {
    removeTemp(dir);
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
    removeTemp(dir);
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
      { file: runner('store'), runner: true, modules: ['memvane/store/tests/unit/test_a.py'] }, { file: 'tests/e2e/x.test.mjs', modules: [] },
    ]), { store: ['memvane/store/tests/unit/test_a.py'] });
  } finally {
    removeTemp(dir);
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
      // The summary line is `ℹ tests N` under the spec reporter and `# tests N` under TAP (CI parts print TAP).
      assert.match(r.stdout, /^(?:ℹ|#) tests \d+$/m);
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
    removeTemp(dir);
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

// git's default core.quotepath=true (CI) quotes a non-ASCII path in line output; -z output never is.
/** Run `fn` with core.quotepath forced to `value` for every git the process starts. */
function withQuotedPaths(value, fn) {
  const forced = { GIT_CONFIG_COUNT: '1', GIT_CONFIG_KEY_0: 'core.quotepath', GIT_CONFIG_VALUE_0: String(value) };
  const saved = Object.fromEntries(Object.keys(forced).map((k) => [k, process.env[k]]));
  Object.assign(process.env, forced);
  try {
    return fn();
  } finally {
    for (const [k, v] of Object.entries(saved)) if (v === undefined) delete process.env[k]; else process.env[k] = v;
  }
}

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
    writeFileSync(join(root, '문서.md'), '# 문서\n');
    git('add', 'a.py', 'odd "name".py', '문서.md');
    git('commit', '-q', '-m', 'change');
    writeFileSync(join(root, 'a.py'), 'A = 1\n');
    writeFileSync(join(root, 'untracked.py'), 'C = 1\n');
    writeFileSync(join(root, '미추적.py'), 'D = 1\n');
    const worktree = changedFiles(root, { base: 'main', mode: 'worktree' });
    assert.deepEqual(worktree.files, ['odd "name".py', 'untracked.py', '문서.md', '미추적.py']);
    assert.equal(worktree.input.dirty, true);
    assert.deepEqual(changedFiles(root, { base: 'main', mode: 'worktree', untracked: false }).files, ['odd "name".py', '문서.md']);
    const commit = changedFiles(root, { base: 'main', mode: 'commit' });
    assert.deepEqual(commit.files, ['a.py', 'odd "name".py', '문서.md']);
    // The same paths, unquoted, whether or not git quotes non-ASCII paths in line output:
    // the diff, the untracked list and the stray walk of commit mode.
    for (const value of [true, false]) {
      const quoted = withQuotedPaths(value, () => changedFiles(root, { base: 'main', mode: 'commit' }));
      assert.deepEqual(quoted.files, commit.files, String(value));
      assert.deepEqual(quoted.input.stray, ['untracked.py', '미추적.py'], String(value));
      assert.deepEqual(withQuotedPaths(value, () => changedFiles(root, { base: 'main', mode: 'worktree' })).files, worktree.files, String(value));
    }
    assert.equal(commit.input.head.length, 40);
    assert.equal(commitInputProblem(commit.input), 'tracked changes are not committed');
    assert.equal(commitInputProblem(worktree.input), null);
    assert.throws(() => parseArgs(['--files', '']), /at least one path/);
    assert.throws(() => parseArgs(['--mode', 'head']), /worktree or commit/);
    assert.throws(() => parseArgs(['--files', 'a.py', '--mode', 'commit']), /--files and --mode commit exclude each other/);
  } finally {
    removeTemp(root);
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
    // A global ignore may list dist/; the repository commits ui/dist.
    git('add', '-f', 'ui/dist/index.html');
    git('commit', '-q', '-m', 'base');
    git('checkout', '-q', '-b', 'feature');
    writeFileSync(join(root, 'memvane/store/view.py'), 'X = 2\n');
    git('commit', '-q', '-am', 'change');
    // Derived directories are no input.
    mkdirSync(join(root, 'memvane/store/__pycache__'));
    writeFileSync(join(root, 'memvane/store/__pycache__/view.cpython-39.pyc'), '');
    for (const dir of ['node_modules/x', 'ui/node_modules/y', '.ruff_cache']) mkdirSync(join(root, dir), { recursive: true });
    assert.deepEqual(planFor(root, { base: 'main', mode: 'commit' }).input.stray, []);
    const stray = [
      // An untracked test module next to the commit: the runner would run it although HEAD has no such file.
      ['memvane/store/tests/unit/test_extra.py', 'X = 1\n'],
      // An ignored file a guard walks.
      ['.DS_Store', '', '.DS_Store\n'],
      // An empty skill directory counts as a skill for the skill guard.
      ['skills/example/', null],
      ['notes.txt', 'a root file outside the checked trees\n'],
      // A dependency or bytecode directory inside ui/dist, which static reads file by file.
      ['ui/dist/node_modules/', null],
      ['ui/dist/__pycache__/', null],
      ['memvane/store/node_modules/', null],
      // Python writes bytecode only beside a .py source: one under skills/ or ui/ is read as input.
      ['skills/__pycache__/', null],
      ['ui/__pycache__/', null],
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
      removeTemp(join(root, path));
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
    removeTemp(dir);
  }
  // In this repository Node's discovery is the runners and the standalone files of the parts.
  assert.deepEqual(nodeTestFiles(ROOT), [...runnerFiles(ROOT), ...standaloneTestFiles(ROOT)].sort());
});

test('every domain runner has a context in the map and every context has a runner', () => {
  const contexts = Object.keys(JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8')).contexts).sort();
  const runners = [...new Set(runnerFiles(ROOT).map((f) => moduleDomain(f).slice('memvane/'.length)))].sort();
  assert.deepEqual(runners, contexts);
  assert.deepEqual(realPlan(['docs/settings.md']).errors, []);
});

test('an unknown domain reports the actual file of each runner', () => {
  const general = 'memvane/example/tests/run.test.mjs';
  const wiki = 'memvane/example/tests/run-wiki.test.mjs';
  assert.deepEqual(planErrors({ contexts: {} }, [general, wiki]), [
    `runner ${wiki} has no context`,
    `runner ${general} has no context`,
  ]);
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

test('the real repository: unresolved imports are the known four, and the session-start dashboard is a detached launch', () => {
  const { scan } = realInputs();
  assert.equal(scan.targets.ui.module, 'memvane.ui.cli');
  assert.ok(scan.targets.ui.refs.length > 0);
  // host_response starts `entry/run.py ui` detached for the dashboard: the hook-serve command does not run ui.
  assert.ok(!(scan.executed['memvane/host/host_response.py']?.commands || []).includes('ui'));
  // A launching function runs the module constant it names: the logs tests run skills/logs through LOGS.
  assert.ok(scan.executed['memvane/diagnostics/tests/integration/test_event_queries.py'].refs.includes('skills/logs/scripts/logs.py'));
  // The dispatcher's TARGETS import, a test that loads names from data, the import check of every module, and
  // the embedding worker that loads an npm package from its configuration.
  assert.deepEqual(Object.entries(scan.unresolved).filter(([, calls]) => calls.import).map(([file]) => file).sort(), [
    'entry/run.py', 'memvane/learning/tests/unit/test_state_model.py', 'memvane/provider/adapters/laya_local_embed_worker.mjs',
    'tests/structure/import_all.py',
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

test('the real repository: representative changes select exactly the tests that consume them', () => {
  const { runners, standalone } = realInputs();
  const shape = (result) => ({
    scope: result.scope,
    runners: Object.fromEntries(Object.entries(moduleSelection(result.tests)).map(([domain, modules]) => [domain, modules.length])),
    standalone: result.tests.filter((t) => !t.runner).map((t) => t.file),
  });
  const guards = (...extra) => ['tests/memvane-naming-guard.test.mjs', 'tests/structure/affected-tests.test.mjs',
    'tests/structure/guard-rules.test.mjs', 'tests/structure/learning-state.test.mjs', 'tests/structure/release-smoke.test.mjs',
    'tests/structure/static.test.mjs', 'tests/structure/test-parts.test.mjs', 'tests/structure/test-timing.test.mjs', ...extra].sort();
  // ui: its own modules, and the modules that run the ui command or import the dispatcher.
  const ui = realPlan(['memvane/ui/lifecycle.py']);
  assert.deepEqual(shape(ui), {
    scope: 'selected',
    runners: { diagnostics: 2, host: 1, learning: 16, runtime: 1, ui: 12, 'wiki/compile': 5 },
    standalone: guards('tests/manual-skills.test.mjs'),
  });
  assert.ok(modulesOf(ui, 'wiki/compile').includes('memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py'));
  assert.ok(moduleSelection(ui.tests)['wiki/compile'].includes('memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py'));
  // app/api.py holds a docstring only: the test that loads names from data is the one Python reader.
  const api = realPlan(['memvane/app/api.py']);
  assert.deepEqual(shape(api), { scope: 'selected', runners: { learning: 1 }, standalone: guards() });
  assert.deepEqual(api.tests.find((t) => t.runner).modules, ['memvane/learning/tests/unit/test_state_model.py']);
  // A document: the tests that read it or name its path, and the document guards.
  const settings = realPlan(['docs/settings.md']);
  assert.deepEqual(settings.tests.filter((t) => t.runner).flatMap((t) => t.modules),
    ['memvane/recall/tests/unit/test_fusion.py', 'memvane/recall/tests/unit/test_keywords.py']);
  assert.deepEqual(shape(settings).standalone, ['tests/docs/cost-budget-docs.test.mjs', 'tests/manual-skills.test.mjs',
    'tests/memvane-naming-guard.test.mjs', 'tests/structure/affected-tests.test.mjs', 'tests/structure/doc-links.test.mjs',
    'tests/structure/release-smoke.test.mjs', 'tests/structure/static.test.mjs']);
  // A skill script: the modules that run it by path, directly or through a module constant.
  const logs = realPlan(['skills/logs/scripts/logs.py']);
  assert.deepEqual(logs.tests.filter((t) => t.runner).flatMap((t) => t.modules), [
    'memvane/diagnostics/tests/integration/test_diagnostic_records.py', 'memvane/diagnostics/tests/integration/test_event_queries.py',
    'memvane/diagnostics/tests/integration/test_event_refusal_counter.py',
    'memvane/learning/tests/integration/test_learning_check_110.py', 'memvane/learning/tests/integration/test_teacher_events_121.py',
    'memvane/learning/tests/integration/test_visibility_122.py', 'memvane/learning/tests/unit/test_state_model.py',
    'memvane/recall/tests/integration/test_required_selection.py', 'memvane/recall/tests/integration/test_schema3_recall.py',
  ]);
  assert.deepEqual(shape(logs).standalone, guards('tests/manual-skills.test.mjs', 'tests/skills/logs-slo.test.mjs', 'tests/skills/logs-unified.test.mjs'));
  // A document of a shared layer and a support test file select themselves, a CI workflow runs everything.
  assert.deepEqual(shape(realPlan(['memvane/kernel/README.md'])), { scope: 'selected', runners: {}, standalone: [
    'tests/memvane-naming-guard.test.mjs', 'tests/structure/affected-tests.test.mjs', 'tests/structure/doc-links.test.mjs',
    'tests/structure/guard-rules.test.mjs', 'tests/structure/release-smoke.test.mjs', 'tests/structure/static.test.mjs'] });
  // This checkout's project data (its settings and wiki cards) is no file a product or a test reads:
  // the `.memvane/...` paths they name are a user's project.
  const cards = () => spawnSync('git', ['-C', ROOT, 'ls-files', '-z', '.memvane/wiki'], { encoding: 'utf8', maxBuffer: 64 << 20 })
    .stdout.split('\0').filter((f) => f.endsWith('.md'));
  const card = cards()[0];
  assert.ok(card);
  // Card names are Korean: the NUL list is the same whether git quotes non-ASCII paths or not.
  assert.deepEqual(withQuotedPaths(true, cards), withQuotedPaths(false, cards));
  assert.equal(withQuotedPaths(false, cards).length, cards().length);
  for (const data of ['.memvane/settings.json', card]) {
    const result = realPlan([data]);
    assert.deepEqual([result.scope, result.changes.map((c) => c.kind), result.affected, result.tests], ['selected', ['none'], [], []], data);
  }
  // A README of a code directory a product file joins a path through (memvane/ui/lifecycle.py) is no data it reads.
  const uiDoc = realPlan(['memvane/ui/README.md']);
  assert.deepEqual([uiDoc.affected, shape(uiDoc).runners], [[], {}]);
  assert.ok(!realInputs().scan.refs['memvane/ui/lifecycle.py'].includes('memvane/ui'));
  // A document of a test directory is a document: the link guard reads it.
  const structureDoc = realPlan(['tests/structure/README.md']);
  assert.equal(structureDoc.scope, 'selected');
  assert.deepEqual(shape(structureDoc).runners, {});
  assert.deepEqual(structureDoc.changes.map((c) => c.kind), ['docs']);
  assert.ok(files(structureDoc).includes('tests/structure/doc-links.test.mjs'));
  // A document a product file reads by path (a bundled card rule) selects what a change to its reader selects.
  const reader = shape(realPlan(['memvane/wiki/compile/wiki_compile_worker.py']));
  for (const rule of ['memvane/wiki/card/rules/default.md', 'memvane/wiki/card/rules/novel.md']) {
    const result = realPlan([rule]);
    assert.deepEqual(result.changes.map((c) => c.kind), ['docs'], rule);
    assert.deepEqual(shape(result).runners, reader.runners, rule);
    const compile = result.tests.find((t) => t.file === runner('wiki/compile'));
    for (const module of ['unit/test_compile_decisions.py', 'integration/test_checkout_fingerprints.py']) {
      assert.ok(compile.modules.includes(`memvane/wiki/compile/tests/${module}`), `${rule} ${module}`);
    }
    assert.ok(files(result).includes('tests/structure/doc-links.test.mjs'), rule);
  }
  // The setup command's target: the modules that run setup, the fixture onboarding run, the real one
  // and the full-size wiki receipt run (its installs run setup) listed apart.
  const setup = realPlan(['memvane/app/setup_entry.py']);
  assert.equal(Object.keys(shape(setup).runners).length, 10);
  assert.ok(files(setup).includes('tests/e2e/onboarding-fixture.test.mjs'));
  assert.deepEqual(setup.skipped.map((s) => s.file),
    ['tests/e2e/onboarding-real.test.mjs', 'tests/e2e/wiki-receipt-scale.test.mjs']);
  // A docs/ file that is no .md and no test reads: the guards that read it, no runner.
  const diagram = realPlan(['docs/architecture/dependency-graph.mmd']);
  assert.deepEqual([diagram.scope, shape(diagram).runners], ['selected', {}]);
  // A skill's agent .yaml opens no JavaScript import (the laya worker's computed one).
  assert.deepEqual(shape(realPlan(['skills/query/agents/openai.yaml'])).runners, {});
  // A package __init__.py runs before each module under it: an import of memvane.provider.domain.profile reaches it.
  const domainInit = realPlan(['memvane/provider/domain/__init__.py']);
  assert.ok(domainInit.affected.includes('memvane/provider/api.py'));
  assert.ok(modulesOf(domainInit, 'provider').includes('memvane/provider/tests/unit/test_reattest.py'));
  // A top-level package's __init__.py too: an import of hermes_adapter.plugin reaches it.
  const hermesInit = realPlan(['hermes_adapter/__init__.py']);
  assert.ok(modulesOf(hermesInit, 'host').includes('memvane/host/tests/integration/test_hermes_plugin_adapter.py'));
  assert.ok(modulesOf(hermesInit, 'diagnostics').includes('memvane/diagnostics/tests/integration/test_hermes_diagnostics.py'));
  const support = realPlan(['tests/support/support.test.mjs']);
  assert.equal(support.scope, 'selected');
  assert.match(reasonOf(support, 'tests/support/support.test.mjs'), /^contains /);
  assert.deepEqual(shape(support).runners, {});
  const ci = realPlan(['.github/workflows/test.yml']);
  assert.deepEqual(ci.widen, [{ file: '.github/workflows/test.yml', rule: FULL_RULES[3][0] }]);
  assert.equal(runnersIn(ci).length, runners.length);
  // A shared low layer runs everything.
  assert.equal(realPlan(['memvane/kernel/memvane_paths.py']).scope, 'full');
  for (const [file] of REPO_GUARDS) assert.ok(standalone.includes(file), file);
  for (const file of Object.keys(GATED)) assert.ok(standalone.includes(file), file);
});
