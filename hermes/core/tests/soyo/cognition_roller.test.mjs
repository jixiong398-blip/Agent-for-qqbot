// SPDX-License-Identifier: MIT
import test from 'node:test';
import assert from 'node:assert/strict';
import { CognitionRoller, shouldDispatch, backoffMs } from '../../soyo/dsh/host/cognition-roller.mjs';

test('an in-flight batch is never dispatched twice', () => {
  assert.deepEqual(shouldDispatch({ state: 'in_flight' }, 1000), { dispatch: false, reason: 'in_flight' });
});

test('a due batch is dispatched even after a low-traffic window', () => {
  assert.deepEqual(shouldDispatch({ state: 'due', reason: 'idle' }, 1000), { dispatch: true, reason: 'idle' });
});

test('a waiting or failed batch respects the local backoff', () => {
  assert.equal(shouldDispatch({ state: 'not_due', reason: 'waiting' }, 1000).dispatch, false);
  assert.equal(shouldDispatch({ state: 'due', reason: 'failed-retry' }, 1000, 2000).dispatch, false);
  assert.equal(shouldDispatch({ state: 'due', reason: 'failed-retry' }, 3000, 2000).dispatch, true);
});

test('backoff is bounded and grows with repeated failures', () => {
  assert.equal(backoffMs(0), 60000);
  assert.equal(backoffMs(1), 120000);
  assert.equal(backoffMs(99), 30 * 60 * 1000);
});

test('rolling work requires a fresh connected gateway and enabled cognition', async () => {
  let now = 1000, checks = 0;
  const config = { cognition_enabled: true, qq_enabled: true };
  const roller = new CognitionRoller({ config, now: () => now,
    targets: () => [{ domain: 'owner' }], memory: async () => { checks++; return { state: 'not_due' }; } });
  await roller.tick();
  assert.equal(checks, 0);
  roller.gatewaySync(true);
  await roller.tick();
  assert.equal(checks, 1);
  now += 45000;
  await roller.tick();
  roller.gatewaySync(true);
  roller.gatewaySync(false);
  await roller.tick();
  roller.gatewaySync(true);
  config.cognition_enabled = false;
  roller.start();
  roller.kick('owner');
  await roller.tick();
  assert.equal(roller.timer, undefined);
  assert.equal(roller.kickTimer, undefined);
  config.cognition_enabled = true;
  config.qq_enabled = false;
  await roller.tick();
  assert.equal(checks, 1);
});

test('gateway expiry during durable reservation prevents the model turn', async () => {
  let now = 1000, started = 0;
  const calls = [];
  const roller = new CognitionRoller({ config: { cognition_enabled: true, qq_enabled: true }, now: () => now,
    anchor: async () => ({ status: 'idle', inbox: { nextTurn: [], nextStep: [] } }),
    memory: async args => {
      calls.push(args.action);
      if (args.action === 'cognition_due') return { state: 'due' };
      if (args.action === 'cognition_prepare') return { state: 'prepared', batch_id: 'batch' };
      if (args.action === 'cognition_dispatched') {
        now += 45000;
        return { state: 'dispatched', batch_id: 'batch', task_id: 'task' };
      }
    },
    brains: { async start(_text, _exec, options) { await options.beforeDispatch('task'); started++; } },
  });
  roller.gatewaySync(true);
  await assert.rejects(roller.dispatch({ domain: 'scene', route_id: 'scene' }), /suspended after reservation/);
  assert.deepEqual(calls, ['cognition_due', 'cognition_prepare', 'cognition_dispatched', 'cognition_failed']);
  assert.equal(started, 0);
});
