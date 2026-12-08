// Overview banner grouping (ui/src/alertGroups.ts): rows shown without expanding, by count.
import assert from 'node:assert/strict';
import test from 'node:test';

import { groupAlerts } from '../../../ui/src/alertGroups.ts';

const INSTALL_A = 'a'.repeat(8) + '1'.repeat(24);
const INSTALL_B = 'a'.repeat(8) + '2'.repeat(24);  // the same first eight characters

function alert(code, scope, severity = 'info', message = code) {
  return { code, severity, scope, message, retryInSeconds: null };
}

test('two preparing worktrees of one install are two rows with their own paths', () => {
  const groups = groupAlerts([
    alert('view_preparing', { kind: 'target', targetId: `${INSTALL_A}:${'b'.repeat(12)}` }, 'info', '/w/one'),
    alert('view_preparing', { kind: 'target', targetId: `${INSTALL_A}:${'c'.repeat(12)}` }, 'info', '/w/two'),
  ]);
  assert.deepEqual(groups.map(group => [group.items.length, group.items[0].message]), [[1, '/w/one'], [1, '/w/two']]);
});

test('two installs sharing an id prefix keep their own count and severity', () => {
  const groups = groupAlerts([
    alert('laya_vector_resource_deferred', { kind: 'install', installId: INSTALL_A }, 'info', '3회'),
    alert('laya_vector_resource_deferred', { kind: 'install', installId: INSTALL_B }, 'warn', '12회'),
  ]);
  assert.deepEqual(groups.map(group => [group.severity, group.items.length, group.items[0].message]),
    [['info', 1, '3회'], ['warn', 1, '12회']]);
});

test('other codes still fold into one row per code', () => {
  const groups = groupAlerts([
    alert('needs_extractor', { kind: 'install', installId: INSTALL_A }, 'warn'),
    alert('needs_extractor', { kind: 'install', installId: INSTALL_B }, 'error'),
  ]);
  assert.deepEqual(groups.map(group => [group.severity, group.items.length]), [['error', 2]]);
});
