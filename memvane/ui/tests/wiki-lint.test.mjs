// The Overview line of the wiki lint (ui/src/wikiLint.ts), one text per state.
import assert from 'node:assert/strict';
import test from 'node:test';

import { wikiLintText } from '../../../ui/src/wikiLint.ts';

const EMPTY = { missingRelated: null, ambiguousRelated: null, duplicatePairs: null, unreadable: null,
  checkedAt: null, interrupted: false };
const RESULT = { ...EMPTY, missingRelated: 1, ambiguousRelated: 2, duplicatePairs: 3, unreadable: 0,
  checkedAt: '2026-01-01T00:00:00+00:00' };
const ITEMS = ['대상 없는 related 1', '대상이 여럿인 related 2', '식별자 중복 쌍 3', '읽을 수 없는 카드 0'];
const INTERRUPTED = '점검 중단, 다음 작업 때 이어감';
const line = (summary, items = []) => ({ summary, items });

test('each state of the lint has its line', () => {
  assert.deepEqual(wikiLintText(null), line('위키 점검 꺼짐'));
  assert.deepEqual(wikiLintText({ unavailable: true }), line('위키 점검 확인 불가'));
  assert.deepEqual(wikiLintText(EMPTY), line('위키 점검 전'));
  assert.deepEqual(wikiLintText({ ...EMPTY, interrupted: true }), line(INTERRUPTED));
});

test('a finished lint counts the kinds found and lists every count', () => {
  assert.deepEqual(wikiLintText(RESULT), line('위키 점검 문제 3종류', ITEMS));
  assert.deepEqual(wikiLintText({ ...RESULT, interrupted: true }), line('위키 점검 문제 3종류 · 점검 중단', [...ITEMS, INTERRUPTED]));
  const clean = { ...RESULT, missingRelated: 0, ambiguousRelated: 0, duplicatePairs: 0 };
  const zeros = ['대상 없는 related 0', '대상이 여럿인 related 0', '식별자 중복 쌍 0', '읽을 수 없는 카드 0'];
  assert.deepEqual(wikiLintText(clean), line('위키 점검 문제 없음', zeros));
  assert.deepEqual(wikiLintText({ ...clean, interrupted: true }), line('위키 점검 문제 없음 · 점검 중단', [...zeros, INTERRUPTED]));
});
