// The affected-test selection (scripts/affected_tests.mjs, scripts/affected_refs.py):
// a synthetic repository pins the plan for each kind of change, and the real
// repository keeps every domain runner, context and test file classified.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FILL, FOCUSED_SECONDS, GATED, REPO_GUARDS, classifyChange, contextNames, lastGuardResult, packBatches, plan, planFor, scanRefs,
} from '../../scripts/affected_tests.mjs';
import { pythonModules, runnerFiles, standaloneTestFiles } from '../support/parts.mjs';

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

function withFixture(body) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'memvane-affected-')));
  try {
    for (const [path, text] of Object.entries(FIXTURE)) {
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
    assert.deepEqual(files(result).filter((f) => f.endsWith('run.test.mjs')), [runner('recall'), runner('wiki/card')]);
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
    assert.deepEqual(result.affected, ['entry', 'hooks', 'ui']);
    assert.deepEqual(files(result), [
      runner('ui'), 'tests/e2e/hook.test.mjs', 'tests/memvane-naming-guard.test.mjs', 'tests/structure/static.test.mjs',
    ]);
  });
});

test('a runner does not follow a spawned entry point to every domain, but runs when that file changes', () => {
  withFixture((root) => {
    assert.ok(!files(planFor(root, { files: ['memvane/ui/api.py'] })).includes(runner('store')));
    const result = planFor(root, { files: ['entry/run.py'] });
    assert.ok(files(result).includes(runner('ui')));
    assert.equal(result.tests.find((t) => t.file === runner('ui')).reason, 'names entry/run.py');
  });
});

test('a test file selects only its runner and the test-file guards', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/tests/unit/test_store.py'] });
    assert.deepEqual(result.affected, []);
    assert.deepEqual(files(result), [runner('store'), 'tests/structure/static.test.mjs', 'tests/structure/test-timing.test.mjs']);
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
    assert.equal(result.tests.filter((t) => t.file.endsWith('run.test.mjs')).length, 5);
  });
});

test('batches follow recorded durations: a file over the focused fill runs alone on the long limit', () => {
  withFixture((root) => {
    const result = planFor(root, { files: ['memvane/store/view.py'] });
    const long = result.batches.filter((b) => b.script === 'test:focused:long');
    assert.deepEqual(long.map((b) => b.files), [[runner('recall')]]);
    for (const batch of result.batches.filter((b) => b.script === 'test:focused')) {
      assert.ok(batch.seconds <= FOCUSED_SECONDS * FILL, JSON.stringify(batch));
    }
    assert.deepEqual(result.batches.flatMap((b) => b.files).sort(), files(result));
  });
  const packed = packBatches([{ file: 'a', seconds: 700 }, { file: 'b', seconds: 30 }, { file: 'c', seconds: 20 }]);
  assert.deepEqual(packed.map((b) => [b.script, b.files]), [['test:focused', ['a', 'c']], ['test:focused', ['b']]]);
});

test('the run mode judges a batch by its last guardResult line', () => {
  const out = [
    '{"guardResult":1,"status":"refused","reason":"development_job_busy"}',
    'test output {"guardResult":1}',
    '{"guardResult":1,"status":"passed","completed":true}',
    'a descendant line after the result',
  ].join('\n');
  assert.deepEqual(lastGuardResult(out), { guardResult: 1, status: 'passed', completed: true });
  assert.equal(lastGuardResult('no result\n'), null);
});

test('every domain runner has a context in the map and every context has a runner', () => {
  const contexts = Object.keys(JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8')).contexts).sort();
  const runners = runnerFiles(ROOT).map((f) => f.slice('memvane/'.length, -'/tests/run.test.mjs'.length)).sort();
  assert.deepEqual(runners, contexts);
});

test('every product Python module of the repository belongs to a domain', () => {
  const contexts = contextNames(JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8')));
  const refs = scanRefs(ROOT);
  const bases = new Set(['memvane/__init__.py', 'memvane/wiki/__init__.py']);
  const unowned = Object.keys(refs)
    .filter((f) => f.startsWith('memvane/') && f.endsWith('.py') && !bases.has(f))
    .filter((f) => !['product', 'test'].includes(classifyChange(f, contexts).kind));
  assert.deepEqual(unowned, []);
});

test('the real repository: a leaf domain stays narrow, the kernel reaches every runner, documents run no runner', () => {
  const contextMap = JSON.parse(readFileSync(join(ROOT, 'tests/structure/context-map.json'), 'utf8'));
  const inputs = {
    refs: scanRefs(ROOT), contextMap, durations: JSON.parse(readFileSync(join(ROOT, 'tests/support/durations.json'), 'utf8')),
    runners: runnerFiles(ROOT), standalone: standaloneTestFiles(ROOT), modules: pythonModules(ROOT),
  };
  const runnersOf = (changed) => plan({ ...inputs, changed }).tests.map((t) => t.file).filter((f) => f.endsWith('/run.test.mjs'));
  const ui = runnersOf(['memvane/ui/lifecycle.py']);
  assert.ok(ui.includes(runner('ui')));
  assert.ok(!ui.includes(runner('store')) && !ui.includes(runner('kernel')), ui.join(' '));
  // vectorcache names no other memvane module, so only it may stay out of a kernel change.
  const kernel = runnersOf(['memvane/kernel/memvane_paths.py']);
  assert.deepEqual(inputs.runners.filter((r) => !kernel.includes(r) && r !== runner('vectorcache')), []);
  assert.deepEqual(runnersOf(['docs/settings.md']), []);
  for (const [file] of REPO_GUARDS) assert.ok(inputs.standalone.includes(file), file);
  for (const file of Object.keys(GATED)) assert.ok(inputs.standalone.includes(file), file);
});
