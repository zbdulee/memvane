import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../../../../', import.meta.url));

test('measure admission RSS across one complete real Selector training job', {
  skip: process.env.QMD_MEASURE_ADMISSION_RSS === '1' ? false : 'opt-in real trainer measurement',
}, () => {
  assert.ok(process.env.QMD_LAYA_PYTHON && process.env.QMD_LAYA_MODEL, 'set QMD_LAYA_PYTHON and QMD_LAYA_MODEL');
  const result = spawnSync('python3', ['-B', '-m', 'memvane.learning.tests.model.measure_admission_rss'], {
    cwd: root, encoding: 'utf8',
  });
  process.stdout.write(result.stdout ?? '');
  process.stderr.write(result.stderr ?? '');
  assert.ifError(result.error);
  assert.equal(result.signal, null);
  assert.equal(result.status, 0);
  const rows = result.stdout.trim().split('\n').map(JSON.parse);
  const summary = rows.pop();
  assert.equal(summary.status, 'measured');
  assert.equal(rows.length, summary.processes);
  assert.ok(rows[0].stage.includes('cold_load'));
  assert.ok(rows.at(-1).stage.includes('artifact_save_and_verify'));
  assert.equal(rows.at(-1).group_end, summary.shape.total_groups);
});
