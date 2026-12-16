// Full-size wiki receipt contracts (tests/e2e/wiki_receipt_scale.py). The domain
// suites run the same tests at a small size; these runs repeat them at full size
// and run only when MEMVANE_SCALE_TESTS=1 (`npm run test:scale`).
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {fixtureEnv, fixtureHome, removeTemp} from '../support/temp.mjs';

const enabled = process.env.MEMVANE_SCALE_TESTS === '1';

for (const kind of ['grant', 'retention', 'release', 'settlement']) {
  test(`full-size wiki receipt ${kind} contract`, {
    timeout: 1_750_000,
    skip: enabled ? false : 'requires MEMVANE_SCALE_TESTS=1 (npm run test:scale)',
  }, () => {
    const fixture = fixtureHome('mvw');
    try {
      const result = spawnSync('python3', ['-B', 'tests/e2e/wiki_receipt_scale.py', kind],
        {cwd: process.cwd(), encoding: 'utf8', timeout: 1_700_000,
         env: fixtureEnv(fixture, {MEMVANE_SCALE_TESTS: '1'})});
      process.stdout.write(result.stdout || ''); process.stderr.write(result.stderr || '');
      assert.equal(result.signal, null); assert.equal(result.status, 0);
      assert.match(result.stdout, new RegExp(`WIKI_RECEIPT_SCALE ${kind} ran=[1-9]\\d* skipped=0`));
    } finally { removeTemp(fixture.home); }
  });
}
