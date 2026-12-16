import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const ui = join(root, 'ui');
const pythonSources = ['memvane', 'entry', 'hermes_adapter'];
const complexityLimit = 10;
const duplicationLimit = 3;

function run(command, args, { cwd = root, violations = false } = {}) {
  const result = spawnSync(command, args, { cwd, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 });
  if (result.error) throw result.error;
  if (result.status !== 0 && !(violations && result.status === 1)) {
    throw new Error(`${command} exited with ${result.status ?? result.signal}:\n${result.stderr || result.stdout}`);
  }
  return result.stdout;
}

function projectPath(filename) {
  return relative(root, filename).split(sep).join('/');
}

function add(scores, file, label, value) {
  const key = `${projectPath(file)}:${label}`;
  const group = scores.get(key) ?? [];
  group.push(Number(value));
  scores.set(key, group);
}

function measureComplexity() {
  const scores = new Map();
  const python = JSON.parse(run('ruff', [
    'check', '--select', 'C901', '--ignore-noqa', '--output-format', 'json', ...pythonSources,
  ], { violations: true }));
  for (const issue of python) {
    const match = /^`(.+)` is too complex \((\d+) > \d+\)$/.exec(issue.message);
    if (issue.code !== 'C901' || !match) throw new Error(`Ruff: ${issue.filename}: ${issue.message}`);
    add(scores, issue.filename, match[1], match[2]);
  }
  const frontend = JSON.parse(run(join(ui, 'node_modules', '.bin', 'eslint'), [
    'src', '--rule', `complexity: [error, ${complexityLimit}]`, '--format', 'json',
  ], { cwd: ui, violations: true }));
  for (const { filePath, messages } of frontend) {
    for (const issue of messages) {
      const match = /^(.+) has a complexity of (\d+)\. Maximum allowed is \d+\.$/.exec(issue.message);
      if (issue.ruleId !== 'complexity' || !match) throw new Error(`ESLint: ${filePath}: ${issue.message}`);
      add(scores, filePath, match[1], match[2]);
    }
  }
  return Object.fromEntries([...scores].sort(([left], [right]) => left.localeCompare(right, 'en'))
    .map(([symbol, values]) => [symbol, values.sort((left, right) => right - left)]));
}

function measureDuplication() {
  const temp = mkdtempSync(join(tmpdir(), 'memvane-quality-'));
  try {
    run(join(ui, 'node_modules', '.bin', 'jscpd'), [
      ...pythonSources, 'ui/src', '--format', 'python,javascript,typescript,tsx',
      '--ignore', '**/tests/**,**/test/**,**/__pycache__/**,**/memvane/_vendor/pathspec/**',
      '--mode', 'mild', '--min-lines', '5', '--min-tokens', '50',
      '--max-lines', '100000', '--max-size', '10mb',
      '--reporters', 'json', '--output', temp, '--noTips',
    ]);
    const { statistics } = JSON.parse(readFileSync(join(temp, 'jscpd-report.json'), 'utf8'));
    const { lines, sources, duplicatedLines } = statistics.total;
    if (!(lines > 0 && sources > 0 && Number.isInteger(duplicatedLines))) {
      throw new Error('jscpd reported no usable source coverage');
    }
    return { lines, sources, duplicatedLines, percentage: duplicatedLines * 100 / lines };
  } finally {
    rmSync(temp, { recursive: true, force: true });
  }
}

const complexity = measureComplexity();
const duplication = measureDuplication();
if (process.argv.includes('--measure')) {
  console.log(JSON.stringify({ complexity, duplication }, null, 2));
} else {
  const baseline = JSON.parse(readFileSync(join(root, 'scripts', 'code-quality-baseline.json'), 'utf8'));
  for (const [symbol, scores] of Object.entries(complexity)) {
    for (const [index, score] of scores.entries()) {
      const ceiling = baseline[symbol]?.[index] ?? complexityLimit;
      if (score > ceiling) {
        console.error(`${symbol} complexity ${score} exceeds ${ceiling}`);
        process.exitCode = 1;
      }
    }
  }
  console.log(`Duplication: ${duplication.percentage.toFixed(2)}% across ${duplication.sources} files (limit ${duplicationLimit}%)`);
  if (duplication.percentage > duplicationLimit) process.exitCode = 1;
}
