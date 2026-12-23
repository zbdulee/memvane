// The Overview line of the wiki lint (ui/src/wikiLint.ts), one text per state.
import assert from 'node:assert/strict';
import test from 'node:test';

import { wikiLintText } from '../../../ui/src/wikiLint.ts';

const EMPTY = { missingRelated: null, ambiguousRelated: null, duplicatePairs: null, unreadable: null,
  checkedAt: null, interrupted: false };
const RESULT = { ...EMPTY, missingRelated: 1, ambiguousRelated: 2, duplicatePairs: 3, unreadable: 0,
  checkedAt: '2026-01-01T00:00:00+00:00' };
const COUNTS = '대상 없는 related 1 · 대상이 여럿인 related 2 · 식별자 중복 쌍 3 · 읽을 수 없는 카드 0';

test('each state of the lint has its line', () => {
  assert.equal(wikiLintText(null), '위키 점검 꺼짐');
  assert.equal(wikiLintText({ unavailable: true }), '위키 점검 확인 불가');
  assert.equal(wikiLintText(EMPTY), '위키 점검 전');
  assert.equal(wikiLintText({ ...EMPTY, interrupted: true }), '점검 중단, 다음 작업 때 이어감');
  assert.equal(wikiLintText(RESULT), COUNTS);
  assert.equal(wikiLintText({ ...RESULT, interrupted: true }), `${COUNTS} · 점검 중단, 다음 작업 때 이어감`);
});
