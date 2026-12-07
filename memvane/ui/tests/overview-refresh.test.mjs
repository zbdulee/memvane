// The dashboard's Overview refresh gate (ui/src/overviewRefresh.ts): loads started and in flight, by count.
import assert from 'node:assert/strict';
import test from 'node:test';

import { RefreshGate } from '../../../ui/src/overviewRefresh.ts';

function slowLoads() {
  const state = { started: 0, active: 0, maxActive: 0, release: [], visible: true };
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
  const gate = new RefreshGate(load, () => state.visible);
  return { state, gate, finishOne };
}

test('requests during a running load coalesce into one follow-up', async () => {
  const { state, gate, finishOne } = slowLoads();
  gate.request();
  for (let i = 0; i < 5; i += 1) gate.request();  // events_updated, runtime_updated, session_started...
  assert.deepEqual([state.started, state.active], [1, 1]);
  await finishOne();
  assert.deepEqual([state.started, state.active], [2, 1]);
  await finishOne();
  assert.deepEqual([state.started, state.active, state.maxActive, gate.busy], [2, 0, 1, false]);
  gate.request();
  assert.equal(state.started, 3);
  await finishOne();
});

test('a hidden tab loads nothing until it is visible, then once', async () => {
  const { state, gate, finishOne } = slowLoads();
  state.visible = false;
  gate.request();
  gate.request();
  assert.equal(state.started, 0);
  state.visible = true;
  gate.visible();  // visibilitychange
  gate.visible();  // focus right after
  assert.equal(state.started, 1);
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
});

test('a follow-up queued while visible waits if the tab is hidden when its turn comes', async () => {
  const { state, gate, finishOne } = slowLoads();
  gate.request();
  gate.request();  // queued behind the running load
  state.visible = false;
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
  gate.request();  // an event while hidden joins the same pending refresh
  assert.equal(state.started, 1);
  state.visible = true;
  gate.visible();
  gate.visible();
  assert.equal(state.started, 2);
  await finishOne();
  assert.equal(state.started, 2);
});

test('refreshes asked during a rescan wait for it and run once after', async () => {
  const { state, gate, finishOne } = slowLoads();
  gate.hold();
  gate.request();
  gate.request();
  assert.equal(state.started, 0);
  gate.release();
  assert.equal(state.started, 1);
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
});

test('a load in flight when a rescan starts runs no follow-up until the rescan ends', async () => {
  const { state, gate, finishOne } = slowLoads();
  gate.request();
  gate.hold();
  gate.request();
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
  gate.release();
  assert.equal(state.started, 2);
  await finishOne();
});

test('a refused rescan drops the refreshes asked during it', async () => {
  const { state, gate } = slowLoads();
  gate.hold();
  gate.request();
  gate.release(true);
  assert.deepEqual([state.started, gate.busy], [0, false]);
  gate.request();  // a later event loads as usual
  assert.equal(state.started, 1);
});

test('a failed load leaves the gate usable', async () => {
  let calls = 0;
  const gate = new RefreshGate(async () => { calls += 1; throw new Error('offline'); }, () => true);
  gate.request();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(gate.busy, false);
  gate.request();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2);
});
