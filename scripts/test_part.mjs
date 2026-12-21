#!/usr/bin/env node
// One part of the full suite, under the development guard.
//
//   node scripts/test_part.mjs <k>/<n>     run part k of n (exclusive, 1,800 s)
//   node scripts/test_part.mjs --plan [n]  print each part's recorded seconds (defaults to PARTS)
//
// Parts 1..n-1 run the domain runners only; part n runs every node test file
// serially (file concurrency 1, module concurrency 1).
// In each, a runner starts just the Python modules of that part
// (tests/support/parts.mjs).
import { spawnSync } from 'node:child_process';
import { realpathSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PARTS, assign, parsePart, pythonModules, runnerFiles } from '../tests/support/parts.mjs';
import { recordedDurations } from '../tests/support/runner.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

/** Files, file concurrency and child env for guarded execution of one part. */
export function partRunConfig(part, env = process.env, root = ROOT) {
  const isLast = part.index === part.count;
  const files = isLast ? [] : runnerFiles(root);
  const concurrency = isLast ? '1' : (env.MEMVANE_TEST_CONCURRENCY || '3');
  const childEnv = {
    ...env,
    QMD_SETUP_GUARD_FIXTURE: '1',
    QMD_REAL_MODEL_TESTS: '',
    MEMVANE_SCALE_TESTS: '',
    MEMVANE_TEST_PART: `${part.index}/${part.count}`,
  };
  delete childEnv.MEMVANE_MODULE_SLOT_SOCKET;
  delete childEnv.MEMVANE_MODULE_SLOT_BUDGET;
  if (isLast) {
    childEnv.MEMVANE_TEST_CONCURRENCY = '1';
    childEnv.MEMVANE_MODULE_CONCURRENCY = '1';
  } else if (!childEnv.MEMVANE_MODULE_CONCURRENCY) {
    childEnv.MEMVANE_MODULE_CONCURRENCY = concurrency;
  }
  return { files, concurrency, env: childEnv };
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
  const args = process.argv.slice(2);

  if (args[0] === '--plan') {
    const count = Number(args[1] || PARTS);
    const { parts, loads } = assign(pythonModules(ROOT), recordedDurations(), count);
    parts.forEach((modules, i) => {
      process.stdout.write(`part ${i + 1}/${count}: ${modules.length} modules, ${Math.round(loads[i])} s\n`);
    });
    process.exit(0);
  }

  const part = parsePart(args[0]);
  if (!part) {
    process.stderr.write('usage: node scripts/test_part.mjs <k>/<n> | --plan [n]\n');
    process.exit(2);
  }
  const { files, concurrency, env } = partRunConfig(part, process.env, ROOT);
  const result = spawnSync('python3', ['-B', 'scripts/development_guard.py', '--kind', 'test', '--exclusive',
    '--max-seconds', '1800', '--', 'node', '--test', `--test-concurrency=${concurrency}`, ...files], {
    cwd: ROOT,
    stdio: 'inherit',
    env,
  });
  if (result.error) throw result.error;
  process.exit(result.status === null ? 1 : result.status);
}
