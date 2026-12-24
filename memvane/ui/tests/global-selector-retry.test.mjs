import assert from 'node:assert/strict';
import test from 'node:test';
import {
  globalSelectorBlockedDetail, globalSelectorBlockedLabel, globalSelectorJobStatus, globalSelectorRetryDetail,
  globalSelectorRetryLabel,
} from '../../../ui/src/globalSelectorRetry.ts';

test('resource, priority, inventory and training failure have distinct Selector retry labels', () => {
  const statuses = ['deferred_resource', 'deferred_priority', 'deferred_recovery', 'retry_failed'];
  const labels = statuses.map(globalSelectorRetryLabel);
  assert.deepEqual(labels, ['자원 부족으로 보류', '우선 작업 대기', '상태 확인 대기', '학습 실패 · 재시도 대기']);
  assert.equal(new Set(labels).size, 4);
  assert.deepEqual(['applied', 'blocked', 'superseded', undefined].map(globalSelectorRetryLabel),
                   [undefined, undefined, undefined, undefined]);
});

test('only the memory cap stop has a blocked detail', () => {
  assert.deepEqual(['training_peak_above_approved_cap', 'trainer_failed', null, undefined].map(globalSelectorBlockedDetail),
                   ['메모리 상한 초과', undefined, undefined, undefined]);
});

test('a blocked job keeps its stop label whatever wake is scheduled', () => {
  assert.deepEqual([
    {status: 'blocked', blockedReason: 'trainer_failed'},
    {status: 'blocked', blockedReason: 'training_peak_above_approved_cap'},
    {status: 'retry_failed'}, null, undefined,
  ].map(globalSelectorBlockedLabel), ['학습 중단', '학습 중단 · 메모리 상한 초과', undefined, undefined, undefined]);
});

test('a scheduled wake shows a blocked job as stopped until its rearm, and a retry as a retry', () => {
  const clock = (iso) => `at ${iso}`;
  assert.deepEqual(globalSelectorJobStatus({status: 'blocked', blockedReason: 'trainer_failed', resumeAt: '2026-12-16T00:00:00Z'},
                                           '3시간 뒤', clock),
                   {stopped: true, label: '학습 중단', detail: 'at 2026-12-16T00:00:00Z 재개 예정'});
  assert.deepEqual(globalSelectorJobStatus({status: 'blocked', blockedReason: 'training_peak_above_approved_cap', resumeAt: null},
                                           '3시간 뒤', clock),
                   {stopped: true, label: '학습 중단 · 메모리 상한 초과', detail: '3시간 뒤'});
  assert.deepEqual(globalSelectorJobStatus({status: 'retry_failed'}, '3시간 뒤', clock),
                   {stopped: false, label: '학습 실패 · 재시도 대기', detail: '3시간 뒤'});
  assert.deepEqual(['applied', 'superseded', 'queued'].map((status) => globalSelectorJobStatus({status}, 'x', clock)),
                   [undefined, undefined, undefined]);
  assert.equal(globalSelectorJobStatus(null, 'x', clock), undefined);
});

test('a retry with no wake queued shows the ledger retry time, else its fallback', () => {
  const clock = (iso) => `at ${iso}`;
  assert.deepEqual([
    globalSelectorRetryDetail('2026-12-16T03:00:00Z', 'global-a', clock),
    globalSelectorRetryDetail(null, 'global-a', clock),
    globalSelectorRetryDetail(undefined, null, clock),
  ], ['at 2026-12-16T03:00:00Z 재시도 예정', 'global-a', null]);
});
