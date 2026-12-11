import {test} from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {fixtureEnv, fixtureHome, removeTemp} from '../support/temp.mjs';
import {scaled} from '../support/timing.mjs';

// For store records sealed under another boot's device number, one prompt
// recall through hooks/run-hook spawns as many git children as for current
// records, and one settled sync pass over thirteen views stays within a
// per-view bound (tests/e2e/checkout_cache_e2e.py). darwin only: elsewhere the
// cache is off and both checks skip.
test('recall and sync git children do not grow after the device number moved', {timeout: Math.ceil(scaled(300000))}, () => {
  const fixture = fixtureHome('mvc');
  try {
    const result = spawnSync('python3', ['-B', 'tests/e2e/checkout_cache_e2e.py'],
      {cwd: process.cwd(), encoding: 'utf8', timeout: Math.ceil(scaled(290000)), env: fixtureEnv(fixture, {QMD_SANDBOX: '1'})});
    process.stdout.write(result.stdout || ''); process.stderr.write(result.stderr || '');
    assert.equal(result.signal, null); assert.equal(result.status, 0);
    assert.match(result.stderr, /Ran 2 tests\b/);
  } finally { removeTemp(fixture.home); }
});
