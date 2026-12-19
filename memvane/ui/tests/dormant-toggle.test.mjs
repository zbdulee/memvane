// The tooltip of the dormant-checkout toggle (ui/src/checkoutState.ts): the path-loss
// rule it states matches the registry constants that decide it.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { DORMANT_TOGGLE_TITLE } from '../../../ui/src/checkoutState.ts';

const REGISTRY = new URL('../../registry/memvane_registry.py', import.meta.url);

function constant(source, name) {
  const match = source.match(new RegExp(`^${name} = (.+)$`, 'm'));
  assert.ok(match, `${name} is defined in memvane_registry.py`);
  assert.match(match[1], /^[\d\s*]+$/, `${name} is a product of integers`);
  return match[1].split('*').reduce((product, factor) => product * Number(factor.trim()), 1);
}

test('the toggle tooltip states the registry path-loss rule and the separate index cleanup', () => {
  const source = readFileSync(REGISTRY, 'utf8');
  const graceHours = constant(source, 'MISSING_GRACE_SECONDS') / 3600;
  const observations = constant(source, 'MISSING_OBSERVATIONS');
  const gapSeconds = constant(source, 'OBSERVATION_GAP_SECONDS');

  assert.ok(DORMANT_TOGGLE_TITLE.startsWith('경로 없음·해제됨·이동됨·충돌 상태의 체크아웃.'));
  assert.ok(DORMANT_TOGGLE_TITLE.includes(`최초 소실 뒤 ${graceHours}시간`), DORMANT_TOGGLE_TITLE);
  assert.ok(DORMANT_TOGGLE_TITLE.includes(`${gapSeconds}초 이상 떨어진 관측 ${observations}회`), DORMANT_TOGGLE_TITLE);
  assert.ok(DORMANT_TOGGLE_TITLE.includes('등록 해제'), DORMANT_TOGGLE_TITLE);
  assert.ok(DORMANT_TOGGLE_TITLE.includes('전용 색인은 별도 확인을 거쳐 자동 정리'), DORMANT_TOGGLE_TITLE);
});
