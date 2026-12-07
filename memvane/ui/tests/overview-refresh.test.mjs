// The dashboard's Overview refresh gate (ui/src/overviewRefresh.ts): requests in flight and loads by count.
import assert from 'node:assert/strict';
import test from 'node:test';

import { RefreshGate } from '../../../ui/src/overviewRefresh.ts';

function slowLoads() {
  const state = { started: 0, active: 0, maxActive: 0, release: [] };
  const load = () => {
    state.started += 1;
    state.active += 1;
    state.maxActive = Math.max(state.maxActive, state.active);
    return new Promise(resolve => state.release.push(() => { state.active -= 1; resolve(); }));
  };
  const finishOne = async () => {
    state.release.shift()();
    await new Promise(resolve => setImmediate(resolve));
  };
  return { state, load, finishOne };
}

test('requests during a running load coalesce into one follow-up', async () => {
  const { state, load, finishOne } = slowLoads();
  const gate = new RefreshGate(load);
  gate.request(true);
  for (let i = 0; i < 5; i += 1) gate.request(true);  // events_updated, runtime_updated, overview_updated...
  assert.deepEqual([state.started, state.active], [1, 1]);
  await finishOne();
  assert.deepEqual([state.started, state.active], [2, 1]);
  await finishOne();
  assert.deepEqual([state.started, state.active, state.maxActive, gate.busy], [2, 0, 1, false]);
  gate.request(true);
  assert.equal(state.started, 3);
  await finishOne();
});

test('a hidden tab loads nothing until it is visible, then once', async () => {
  const { state, load, finishOne } = slowLoads();
  const gate = new RefreshGate(load);
  gate.request(false);
  gate.request(false);
  assert.equal(state.started, 0);
  gate.visible();
  gate.visible();
  assert.equal(state.started, 1);
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
});

test('a failed load leaves the gate usable', async () => {
  let calls = 0;
  const gate = new RefreshGate(async () => { calls += 1; throw new Error('offline'); });
  gate.request(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(gate.busy, false);
  gate.request(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2);
});
