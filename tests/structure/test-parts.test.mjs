// The split of the full suite into parts (tests/support/parts.mjs, scripts/test_part.mjs).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SECONDS, PARTS, REST_SECONDS, TIERS, assign, moduleDomain, parsePart, partFilter,
  pythonModules, runnerFiles, standaloneTestFiles } from '../support/parts.mjs';
import { moduleName, recordedDurations, testModules } from '../support/runner.mjs';
import { partRunConfig } from '../../scripts/test_part.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
// The target of one part on the macOS CI job; the guard stops a part at 1,800 s.
const PART_TARGET_SECONDS = 1200;

test('a part is <k>/<n> with k inside n', () => {
  assert.deepEqual(parsePart('2/4'), { index: 2, count: 4 });
  assert.deepEqual(parsePart('1/1'), { index: 1, count: 1 });
  for (const bad of ['', undefined, '0/4', '5/4', '2', '2/0', 'a/b', '2/4/1', ' 2/4']) {
    assert.equal(parsePart(bad), null, String(bad));
  }
});

test('modules go longest first to parts 1..n-1 and the last part carries only the rest', () => {
  const durations = { a: 50, b: 40, c: 30, d: 20 };
  const { parts, loads } = assign(['d', 'new', 'c', 'b', 'a', 'a'], durations, 3, 45);
  // a(50) -> 1, b(40) -> 2, c(30) -> 2 (40 < 50), d(20) -> 1 (50 < 70), new(10) -> 1 (70 <= 70); part 3 holds 0 modules.
  assert.deepEqual(parts, [['a', 'd', 'new'], ['b', 'c'], []]);
  assert.deepEqual(loads, [70 + DEFAULT_SECONDS, 70, 45]);
  assert.deepEqual(assign(['x'], {}, 1, 7), { parts: [['x']], loads: [7 + DEFAULT_SECONDS] });
});

test('assign spreads heavy modules of one domain across parts 1..n-1', () => {
  const durations = {
    'memvane/learning/tests/integration/test_a.py': 240,
    'memvane/learning/tests/integration/test_b.py': 130,
    'memvane/learning/tests/integration/test_c.py': 120,
    'memvane/other/tests/integration/test_x.py': 180,
    'memvane/other/tests/integration/test_y.py': 170,
    'memvane/third/tests/integration/test_z.py': 160,
  };
  const { parts } = assign(Object.keys(durations), durations, 4, 450);
  assert.deepEqual(parts[3], []);
  const learningCounts = parts.slice(0, 3).map((part) =>
    part.filter((mod) => moduleDomain(mod) === 'memvane/learning').length);
  assert.deepEqual(learningCounts, [1, 1, 1], `learning modules piled up: ${JSON.stringify(parts)}`);
});

test('every Python test module of the domain runners runs in exactly one part', () => {
  const modules = pythonModules(ROOT);
  const runners = runnerFiles(ROOT);
  assert.ok(runners.length >= 25, `runners ${runners.length}`);
  // What the runners start: the tier directories next to each runner file.
  const started = new Set();
  for (const runner of runners) {
    const source = readFileSync(join(ROOT, runner), 'utf8');
    const named = /tiers:\s*\[([^\]]*)\]/.exec(source);
    const tiers = named ? named[1].split(',').map((tier) => tier.trim().replace(/['"]/g, '')) : ['unit', 'integration'];
    for (const tier of tiers) {
      assert.ok(TIERS.includes(tier), `${runner}: tier ${tier} is not one parts.mjs splits`);
      for (const file of testModules(join(ROOT, dirname(runner), tier), ROOT)) {
        assert.ok(!started.has(file), `${file} is started by more than one runner`);
        started.add(file);
      }
    }
  }
  // No runner starts a module the split does not know, and no tier module is left without a runner.
  assert.deepEqual([...started].sort(), modules);
  assert.ok(started.size >= 339, `modules ${started.size}`);
  const durations = recordedDurations();
  for (const count of [1, 2, 3, PARTS, PARTS + 1]) {
    const seen = new Map();
    for (let index = 1; index <= count; index += 1) {
      const inPart = partFilter(`${index}/${count}`, durations, ROOT);
      for (const module of started) if (inPart(module)) seen.set(module, (seen.get(module) || 0) + 1);
    }
    assert.equal(seen.size, started.size, `${count} parts cover every module`);
    assert.ok([...seen.values()].every((times) => times === 1), `${count} parts: no module twice`);
    if (count > 1) {
      const inLast = partFilter(`${count}/${count}`, durations, ROOT);
      const lastModules = [...started].filter(inLast);
      assert.deepEqual(lastModules, [], `${count} parts: last part runs no tier Python module`);
    }
  }
  // Without a part every module runs; a module outside the tier directories runs in the last part.
  assert.ok(partFilter(undefined, durations, ROOT)('anything'));
  assert.ok(partFilter(`${PARTS}/${PARTS}`, durations, ROOT)('memvane/x/tests/other/test_y.py'));
  assert.ok(!partFilter(`1/${PARTS}`, durations, ROOT)('memvane/x/tests/other/test_y.py'));
});

test('standalone JS/e2e/model tests remain in the last part and duplicate no tier Python runner module', () => {
  const standalone = standaloneTestFiles(ROOT);
  const standaloneSet = new Set(standalone);
  for (const required of [
    'memvane/provider/tests/laya-qmd-chunking.test.mjs',
    'memvane/resident/tests/resident-model-smoke.test.mjs',
    'memvane/resident/tests/resident-smoke-fixture.test.mjs',
    'tests/e2e/checkout-cache.test.mjs',
    'tests/e2e/handoff-four-processes.test.mjs',
    'tests/e2e/onboarding-fixture.test.mjs',
    'tests/e2e/onboarding-real.test.mjs',
    'tests/e2e/query-skill.test.mjs',
    'tests/e2e/reattest-hook.test.mjs',
    'tests/e2e/recall-e2e.test.mjs',
    'tests/e2e/run-hook-unselected-project.test.mjs',
    'tests/e2e/sync-profile-scale.test.mjs',
    'tests/e2e/update-skill.test.mjs',
    'tests/e2e/wiki-db-provenance.test.mjs',
    'tests/e2e/wiki-pipeline-e2e.test.mjs',
    'tests/e2e/wiki-receipt-scale.test.mjs',
    'tests/structure/static.test.mjs',
    'tests/structure/test-parts.test.mjs',
    'tests/support/support.test.mjs',
  ]) {
    assert.ok(standaloneSet.has(required), `missing standalone test ${required}`);
  }
  const tierModules = pythonModules(ROOT);
  const tierDotted = new Set(tierModules.map(moduleName));
  const tierFiles = new Set(tierModules);
  const duplicates = [];
  for (const file of standalone) {
    const source = readFileSync(join(ROOT, file), 'utf8');
    if (!/\bunittest\b/.test(source)) continue;
    for (const dotted of tierDotted) {
      if (source.includes(dotted)) duplicates.push(`${file} -> ${dotted}`);
    }
    const discover = /'-s',\s*'([^']+)'[\s\S]*?'-p',\s*'(test_[^']+\.py)'/.exec(source);
    if (discover) {
      const candidate = `${discover[1].replace(/\/$/, '')}/${discover[2]}`;
      if (tierFiles.has(candidate)) duplicates.push(`${file} -> ${candidate}`);
    }
  }
  assert.deepEqual(duplicates, []);
});

test('the recorded durations keep every part of npm test under its target', () => {
  const { loads } = assign(pythonModules(ROOT), recordedDurations(), PARTS);
  assert.ok(REST_SECONDS > 0);
  for (const [index, seconds] of loads.entries()) {
    assert.ok(seconds <= PART_TARGET_SECONDS,
      `part ${index + 1}/${PARTS} records ${Math.round(seconds)} s: add a part (parts.mjs PARTS, package.json, the CI matrix and the docs that state the part count)`);
  }
});

test('npm test and CI run the same parts', () => {
  const scripts = JSON.parse(readFileSync(join(ROOT, 'package.json'), 'utf8')).scripts;
  const names = Array.from({ length: PARTS }, (_, i) => `test:part${i + 1}`);
  assert.equal(scripts.test, names.map((name) => `npm run ${name}`).join(' && '));
  names.forEach((name, i) => assert.equal(scripts[name], `node scripts/test_part.mjs ${i + 1}/${PARTS}`));
  assert.equal(scripts[`test:part${PARTS + 1}`], undefined);
  const workflow = readFileSync(join(ROOT, '.github', 'workflows', 'test.yml'), 'utf8');
  const shards = `shard: [${names.map((_, i) => i + 1).join(', ')}]`;
  assert.equal(workflow.split(shards).length - 1, 2, 'both CI jobs run every part');
  assert.match(scripts['test:scale'], /MEMVANE_SCALE_TESTS=1/);
  assert.match(scripts['test:scale'], /MEMVANE_MODULE_CONCURRENCY=1/);
  assert.match(scripts['test:scale'], /--test-concurrency=1/);
  assert.match(scripts['test:scale'], /tests\/e2e\/sync-profile-scale\.test\.mjs/);
  assert.match(scripts['test:scale'], /tests\/e2e\/wiki-receipt-scale\.test\.mjs/);
  assert.equal(scripts['test:focused:long'],
    scripts['test:focused'].replace(' --kind test -- ', ' --kind test --max-seconds 1800 -- '));
  assert.notEqual(scripts['test:focused:long'], scripts['test:focused']);
});

test('Python parts pass requested concurrency while the last part stays serial for files and modules', () => {
  const runners = runnerFiles(ROOT);
  const p1Default = partRunConfig({ index: 1, count: PARTS }, {
    MEMVANE_MODULE_SLOT_SOCKET: '/tmp/stale.sock',
    MEMVANE_MODULE_SLOT_BUDGET: '3',
  }, ROOT);
  assert.deepEqual(p1Default.files, runners);
  assert.equal(p1Default.concurrency, '3');
  assert.equal(p1Default.env.MEMVANE_MODULE_CONCURRENCY, '3');
  assert.equal(p1Default.env.MEMVANE_MODULE_SLOT_SOCKET, undefined);
  assert.equal(p1Default.env.MEMVANE_MODULE_SLOT_BUDGET, undefined);
  assert.equal(p1Default.env.MEMVANE_TEST_PART, `1/${PARTS}`);

  const p1CiSerial = partRunConfig({ index: 1, count: PARTS }, {
    MEMVANE_TEST_CONCURRENCY: '1',
  }, ROOT);
  assert.equal(p1CiSerial.concurrency, '1');
  assert.equal(p1CiSerial.env.MEMVANE_MODULE_CONCURRENCY, '1');

  const lastPythonPart = partRunConfig({ index: PARTS - 1, count: PARTS }, {
    MEMVANE_TEST_CONCURRENCY: '1',
    MEMVANE_MODULE_CONCURRENCY: '3',
  }, ROOT);
  assert.deepEqual(lastPythonPart.files, runners);
  assert.equal(lastPythonPart.concurrency, '1');
  assert.equal(lastPythonPart.env.MEMVANE_MODULE_CONCURRENCY, '3');
  assert.equal(lastPythonPart.env.MEMVANE_TEST_PART, `${PARTS - 1}/${PARTS}`);

  const lastPart = partRunConfig({ index: PARTS, count: PARTS }, {
    MEMVANE_TEST_CONCURRENCY: '3',
    MEMVANE_MODULE_CONCURRENCY: '3',
    MEMVANE_MODULE_SLOT_SOCKET: '/tmp/stale.sock',
    MEMVANE_MODULE_SLOT_BUDGET: '3',
    MEMVANE_SCALE_TESTS: '1',
  }, ROOT);
  assert.deepEqual(lastPart.files, []);
  assert.equal(lastPart.concurrency, '1');
  assert.equal(lastPart.env.MEMVANE_TEST_CONCURRENCY, '1');
  assert.equal(lastPart.env.MEMVANE_MODULE_CONCURRENCY, '1');
  assert.equal(lastPart.env.MEMVANE_MODULE_SLOT_SOCKET, undefined);
  assert.equal(lastPart.env.MEMVANE_MODULE_SLOT_BUDGET, undefined);
  assert.equal(lastPart.env.MEMVANE_SCALE_TESTS, '');
  assert.equal(lastPart.env.MEMVANE_TEST_PART, `${PARTS}/${PARTS}`);
});
