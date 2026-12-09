// The dashboard's Overview refresh gate (ui/src/overviewRefresh.ts): loads started and in flight, by count.
import assert from 'node:assert/strict';
import test from 'node:test';

import { OverviewRescan, RefreshGate, runRescan } from '../../../ui/src/overviewRefresh.ts';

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
  const done = gate.rescan(post, value => seen.applied.push(value), error => {
    seen.error = error;
    return error === refusal;
  });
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

test('an error thrown while applying the answer is not a POST failure and still releases the gate', async () => {
  const { state, gate, finishOne } = slowLoads();
  const broken = new Error('apply');
  const failed = [];
  const done = gate.rescan(async () => 'fresh', () => { throw broken; }, error => {
    failed.push(error);
    return true;
  });
  gate.request();
  await assert.rejects(done, broken);
  assert.deepEqual([failed, state.started], [[], 1]);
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

// The client's ApiError, by its shape: the gate module reads status, code and message.
class Refusal extends Error {
  constructor(code) {
    super(`refused: ${code}`);
    this.status = 409;
    this.code = code;
  }
}

function autoRescanFixture() {
  let now = 0;
  let posts = 0;
  const rescan = new OverviewRescan(() => now);
  const context = {state: 'stale', visible: true, writable: true};
  return {
    rescan, context,
    advance: ms => { now += ms; },
    get posts() { return posts; },
    request(mode = 'automatic') {
      if (rescan.tryStart(mode, context)) posts += 1;
    },
  };
}

test('only a visible writable stale snapshot starts an automatic rescan', () => {
  const fixture = autoRescanFixture();
  const {context} = fixture;
  for (const state of [undefined, 'complete', 'absent', 'busy', 'recovery_required']) {
    context.state = state;
    fixture.request();
  }
  context.state = 'stale';
  context.writable = false;
  fixture.request();
  context.writable = true;
  context.visible = false;
  fixture.request();
  assert.equal(fixture.posts, 0);
  context.visible = true;
  fixture.request();
  fixture.request(); // window focus after visibilitychange
  fixture.request('manual');
  assert.equal(fixture.posts, 1);
  fixture.rescan.finish(true);
  context.state = 'complete';
  fixture.request();
  assert.equal(fixture.posts, 1);
});

test('a failed rescan defers automatic attempts for at least ten minutes', () => {
  const fixture = autoRescanFixture();
  fixture.request();
  fixture.advance(5000); // Time spent in the POST does not count toward the backoff.
  fixture.rescan.finish(false);
  fixture.advance(599999);
  fixture.request();
  assert.equal(fixture.posts, 1);
  assert.ok(fixture.rescan.retryDelay > 0);
  fixture.advance(1);
  assert.equal(fixture.rescan.retryDelay, 0);
  fixture.context.visible = false;
  fixture.request();
  assert.equal(fixture.posts, 1);
  fixture.context.visible = true;
  fixture.request();
  assert.equal(fixture.posts, 2);
});

test('manual rescan can run during backoff but shares the in-flight lock', () => {
  const fixture = autoRescanFixture();
  fixture.request();
  fixture.rescan.finish(false);
  fixture.request();
  fixture.request('manual');
  fixture.request('manual');
  fixture.advance(600000);
  fixture.request();
  assert.equal(fixture.posts, 2);
  fixture.rescan.finish(true);
  assert.equal(fixture.rescan.retryDelay, 0);
});

// The dashboard's rescan (App.useOverview): the real runRescan with handlers that log what they do,
// in order with the loads the gate starts.
function dashboardRescan(gate, log) {
  let answer, refuse;
  const post = () => new Promise((resolve, reject) => { answer = resolve; refuse = reject; });
  const done = runRescan(gate, post, {
    apply: value => log.push(`apply:${value}`),
    refused: message => log.push(`notice:${message}`),
    failed: error => log.push(`error:${error.message}`),
  });
  const settle = async () => { await done; await new Promise(resolve => setImmediate(resolve)); };
  return {
    answer: async value => { answer(value); await settle(); },
    refuse: async error => { refuse(error); await settle(); },
  };
}

function loggedLoads(log) {
  const loads = slowLoads();
  const gate = new RefreshGate(() => { log.push('GET'); return Promise.resolve(); }, () => loads.state.visible,
    loads.timers, 500);
  return { gate, timers: loads.timers };
}

test('another rescan running: the refresh already waiting and the one asked after join into one GET', async () => {
  const log = [];
  const { gate, timers } = loggedLoads(log);
  const rescan = dashboardRescan(gate, log);
  gate.schedule();
  timers.fire();  // an event's debounce ran out during the POST: a refresh waits behind the hold
  await rescan.refuse(new Refusal('check_running'));
  assert.deepEqual(log, ['notice:refused: check_running', 'GET']);
});

test('a hot-journal refusal through the dashboard path starts no GET', async () => {
  const log = [];
  const { gate, timers } = loggedLoads(log);
  const rescan = dashboardRescan(gate, log);
  gate.schedule();
  timers.fire();
  gate.schedule();
  await rescan.refuse(new Refusal('precheck_unavailable'));
  timers.fire();
  assert.deepEqual(log, ['notice:refused: precheck_unavailable']);
});

test('a failed rescan is shown before the waiting refresh starts', async () => {
  const log = [];
  const { gate, timers } = loggedLoads(log);
  const rescan = dashboardRescan(gate, log);
  gate.schedule();
  timers.fire();
  await rescan.refuse(new Error('offline'));
  assert.deepEqual(log, ['error:offline', 'GET']);
});

test('a rescan answer is applied before the waiting refresh starts', async () => {
  const log = [];
  const { gate, timers } = loggedLoads(log);
  const rescan = dashboardRescan(gate, log);
  gate.schedule();
  timers.fire();
  await rescan.answer('fresh');
  assert.deepEqual(log, ['apply:fresh', 'GET']);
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
