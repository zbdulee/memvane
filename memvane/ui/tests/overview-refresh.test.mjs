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
  const timers = fakeTimers();
  const gate = new RefreshGate(load, () => state.visible, timers, 500);
  return { state, gate, finishOne, timers };
}

// The debounce's timers, fired by hand.
function fakeTimers() {
  const pending = new Map();
  let next = 0;
  return {
    set(run) { next += 1; pending.set(next, run); return next; },
    clear(handle) { pending.delete(handle); },
    get count() { return pending.size; },
    fire() {
      const runs = [...pending.values()];
      pending.clear();
      for (const run of runs) run();
    },
  };
}

// A rescan POST answered by hand, and what the gate saw of it.
function pendingPost(gate, refusal) {
  const seen = { applied: [], error: null };
  let answer, refuse;
  const post = () => new Promise((resolve, reject) => { answer = resolve; refuse = reject; });
  const done = gate.rescan(post, value => seen.applied.push(value), error => error === refusal)
    .catch(error => { seen.error = error; });
  const settle = async () => { await done; await new Promise(resolve => setImmediate(resolve)); };
  return {
    seen,
    answer: async value => { answer(value); await settle(); },
    refuse: async error => { refuse(error); await settle(); },
  };
}

const HOT = { code: 'hot_journal' };
const RUNNING = { code: 'check_running' };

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

test('refreshes asked during a rescan wait for its answer and run once after', async () => {
  const { state, gate, finishOne } = slowLoads();
  const rescan = pendingPost(gate, HOT);
  gate.request();
  gate.request();
  assert.equal(state.started, 0);
  await rescan.answer('fresh');
  assert.deepEqual([rescan.seen.applied, state.started], [['fresh'], 1]);
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
});

test('a load in flight when a rescan starts runs no follow-up until the rescan ends', async () => {
  const { state, gate, finishOne } = slowLoads();
  gate.request();
  const rescan = pendingPost(gate, HOT);
  gate.request();
  await finishOne();
  assert.deepEqual([state.started, gate.busy], [1, false]);
  await rescan.answer('fresh');
  assert.equal(state.started, 2);
  await finishOne();
});

test('a hot-journal refusal drops the event refreshes scheduled before it; later events load once', async () => {
  const { state, gate, timers, finishOne } = slowLoads();
  const rescan = pendingPost(gate, HOT);
  gate.schedule();  // events_updated during the POST, its debounce not yet run out
  await rescan.refuse(HOT);
  assert.deepEqual([rescan.seen.error, timers.count], [HOT, 0]);
  timers.fire();
  assert.deepEqual([state.started, gate.busy], [0, false]);
  gate.schedule();  // an event after the refusal
  timers.fire();
  assert.equal(state.started, 1);
  await finishOne();
});

test('a hot-journal refusal drops the refresh queued and the one a hidden tab put off', async () => {
  const { state, gate, timers } = slowLoads();
  state.visible = false;
  gate.request();  // put off while hidden
  const rescan = pendingPost(gate, HOT);
  gate.schedule();
  timers.fire();  // the debounce ran out during the POST: queued behind the hold
  await rescan.refuse(HOT);
  state.visible = true;
  gate.visible();
  timers.fire();
  assert.deepEqual([state.started, gate.busy], [0, false]);
});

test('a refusal because another rescan runs keeps the scheduled refresh', async () => {
  const { state, gate, timers, finishOne } = slowLoads();
  const rescan = pendingPost(gate, HOT);
  gate.schedule();
  await rescan.refuse(RUNNING);
  assert.deepEqual([rescan.seen.error, timers.count], [RUNNING, 1]);
  timers.fire();
  assert.equal(state.started, 1);
  await finishOne();
});

test('events within the debounce collapse into one load', async () => {
  const { state, gate, timers, finishOne } = slowLoads();
  gate.schedule();
  gate.schedule();
  gate.schedule();
  assert.equal(timers.count, 1);
  timers.fire();
  assert.equal(state.started, 1);
  await finishOne();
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
