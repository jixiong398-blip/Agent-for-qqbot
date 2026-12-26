// SPDX-License-Identifier: MIT
// Historical filename. Committed-stage contract: actual Host/Agent/worker/outbox.
// No OneBot writer, production config, credentials or user sessions are loaded.
// Usage: node qq_final_only_native_probe.mjs <native-runtime> <python> [--drawing|--cognition]
import assert from 'node:assert/strict';
import http from 'node:http';
import { createRequire } from 'node:module';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { mkdir, mkdtemp, cp, symlink, realpath, writeFile, readFile, readdir } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { setTimeout as delay } from 'node:timers/promises';
import { execFile, spawnSync } from 'node:child_process';
import { promisify } from 'node:util';

const [runtime, python, mode] = process.argv.slice(2);
const cognition = mode === '--cognition';
assert(runtime && python, 'Pass the installed native runtime and Python executable.');
const native = resolve(runtime), core = fileURLToPath(new URL('../../', import.meta.url));
// Match the deployed supervisor's explicit worker import/ACL environment.
process.env.SOYO_WORKER_ROOT = core;
process.env.SOYO_PYTHON = resolve(python);
const root = await mkdtemp(join(tmpdir(), 'qq-final-only-'));
process.env.DSH_HOME = join(root, 'dsh');
process.env.DSH_TELEMETRY_DISABLED = '1';
process.env.SOYO_HOST_PERMISSION_MODE = 'workspace-write';
const require = createRequire(join(native, 'package.json'));
const base = createRequire(require.resolve('@deepseek-ai/dsh-base'));
const load = name => {
  const pkg = '@deepseek-ai/dsh-' + name;
  let file;
  try { file = require.resolve(pkg); } catch { file = base.resolve(pkg); }
  return import(pathToFileURL(file).href);
};
if (process.platform === 'win32') {
  // A junction around node_modules changes how Windows resolves pnpm's
  // relative vendor links. Mirror the installer's per-package junctions.
  const scope = '@deepseek-ai';
  await mkdir(join(root, 'node_modules', scope), { recursive: true });
  for (const name of await readdir(join(native, 'node_modules', scope))) {
    const target = await realpath(join(native, 'node_modules', scope, name));
    await symlink(target, join(root, 'node_modules', scope, name), 'junction');
  }
} else await symlink(join(native, 'node_modules'), join(root, 'node_modules'), 'dir');
await cp(join(core, 'soyo/dsh/host'), join(root, 'host'), { recursive: true });
const { workerEnvironment } = await import(pathToFileURL(join(root, 'host/platform.mjs')));
const { Context } = await import(pathToFileURL(require.resolve('@deepseek-ai/cordis')).href);
const { LlmAdapter, createUserMessage } = await load('llm');
const { Session } = await load('session');
const ctx = new Context();
const config = {
  account_id: '900001', admin_ids: ['100001'], memory_private_peers: ['100001'],
  native_root: join(root, 'qq-native'), workspace: join(root, 'work'), action_workdir: join(root, 'work'),
  python: resolve(python), corpus_db: join(root, 'memory/corpus.db'),
  memory_script: join(core, 'soyo/qq/native_memory.py'), data_script: join(core, 'soyo/qq/native_data.py'),
  tool_script: join(core, 'soyo/qq/native_tools.py'), media_root: join(root, 'media'),
  media_script: join(core, 'soyo/qq/native_media.py'),
  soul_file: join(root, 'SOUL.md'), behavior_file: join(root, 'BEHAVIOR.md'),
  host_socket: join(root, 'host.sock'), host_key: 'final_only_fixture_' + 'a'.repeat(40),
  http_url: 'http://127.0.0.1:1', onebot_token: 'fixture-not-a-live-token',
  brain_mode: 'character-action', cognition_enabled: cognition, cognition_min_sources: 2, operator_ui_enabled: false,
  agent_options: { provider: 'final-only-fixture', model: 'synthetic', maxTokens: 2048 },
  action_agent_options: { provider: 'final-only-fixture', model: 'synthetic', maxTokens: 2048 },
  turn_timeout_ms: 30000, qq_private_quiet_window_ms: 1, qq_private_batch_max_wait_ms: 50,
  qq_social_group_ids: ['200001'], qq_social_call_names: ['Fixturebot'],
};
if (process.platform === 'win32' || Buffer.byteLength(config.host_socket) >= 104) {
  const port = http.createServer();
  await new Promise(resolve => port.listen(0, '127.0.0.1', resolve));
  config.host_url = 'http://127.0.0.1:' + port.address().port;
  await new Promise(resolve => port.close(resolve));
}
for (const dir of ['work', 'media', 'dsh']) await mkdir(join(root, dir), { recursive: true, mode: 0o700 });
const drawing = mode === '--drawing';
const pngBytes = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==';
let oldRequest;
let waitForStandalonePhoto;
const providerBodies = [];
const drawingProvider = http.createServer(async (req, res) => {
  let body = '';
  for await (const chunk of req) body += chunk;
  const prompt = JSON.parse(body).prompt;
  providerBodies.push(prompt);
  if (prompt === 'old drawing') { oldRequest = res; return; }
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify({ data: [{ b64_json: pngBytes }] }));
});
if (drawing) {
  await new Promise(resolve => drawingProvider.listen(0, '127.0.0.1', resolve));
  const keyFile = join(root, 'drawing.key');
  await writeFile(keyFile, 'isolated-test-key', { mode: 0o600 });
  config.image_gen = { enabled: true, model: 'fixture', key_file: keyFile, timeout_ms: 25000,
    base_url: `http://127.0.0.1:${drawingProvider.address().port}` };
}
await writeFile(config.soul_file, '# Persona\nFixture character; private thoughts are not publications.\n', { mode: 0o600 });
await writeFile(config.behavior_file, '# Behavior\nUse completed finals only.\n', { mode: 0o600 });
const configFile = join(root, 'config.json');
await writeFile(configFile, JSON.stringify(config), { mode: 0o600 });
if (process.platform === 'win32') {
  const secured = spawnSync(python, ['-B', '-c',
    'import sys;sys.path.insert(0,sys.argv[1]);from soyo.platform import protect;protect(sys.argv[2],directory=True);[protect(p) for p in sys.argv[3:]]',
    core, root, configFile, config.soul_file, config.behavior_file, ...(drawing ? [config.image_gen.key_file] : [])], { encoding: 'utf8' });
  assert.equal(secured.status, 0, secured.stderr);
}
const specs = [
  ['llm'], ['session'], ['session-log-deepseek'], ['typert-registry'], ['agent'],
  ['session-projection'], ['system-prompt', { personaPrefix: '' }], ['tools'],
  ['storage'], ['storage-json', { root: join(root, 'storages') }], ['storage-domain', { backend: 'json' }],
  ['session-persistence-jsonl', { root: join(root, 'sessions'), compression: 'zstd' }],
  ['session-query-sqlite', { path: ':memory:', openAt: 'never' }],
  ['session-projection-cache', { writeEveryEvents: 200, writeIntervalMs: 5000 }],
  ['workspace'], ['sandbox-policy', { mode: 'workspace-write', workspaceRoot: root }],
  ['sandbox-local'], ['fs-sandbox'], ['fs-observation-policy'], ['working-directory'],
  ['subprocess-local'], ['shell-env'], ['jobs-local'], ['user-approval', { policy: 'never' }],
  ['permission-presets', { defaultPreset: 'workspace-write', presets: {
    'workspace-write': { sandbox: 'workspace-write', approval: 'never' },
    'read-only': { sandbox: 'read-only', approval: 'never' },
    'danger-full-access': { sandbox: 'danger-full-access', approval: 'never' },
  } }],
  [process.platform === 'win32' ? 'pwsh-sandbox' : 'bash-sandbox'],
  ['attachment-local'], ['spill-local'], ['spill-policy'], ['subagent'],
  ['agent-loop', { agents: [] }], ['session-checkpoint-policy'],
];
const version = JSON.parse(await readFile(require.resolve('@deepseek-ai/dsh-base/package.json'), 'utf8')).version;
if (version.startsWith('0.2.3-')) {
  specs.splice(8, 0, ['tool-registry-native']);
}
const textOf = message => (message?.content ?? []).filter(block => block.type === 'text').map(block => block.text).join('');
const calls = [], events = [];
const normalFinal = 'FIXTURE_NORMAL_FINAL: 回应温柔一点，think 先是你引用的文字。';
let releaseAction;
const actionGate = new Promise(resolve => { releaseAction = resolve; });
class Fixture extends LlmAdapter {
  async listModels(provider) { return [{ provider, id: 'synthetic', name: 'Final-only fixture' }]; }
  async resolveModel(provider, id) { return { provider, id, name: 'Final-only fixture',
    inputModalities: ['text','image'], context: { contextWindow: 100000 } }; }
  async *stream(options) {
    // Runtime memory notices include earlier case markers; they are not the
    // current input. Select the actual channel/handback frame, not its history.
    const input = options.messages.findLast(message => message.role === 'user' &&
      /^(?:【本轮唯一当前输入】|【我自己交代出去的事回来了|【我自己想开个话题】)/.test(textOf(message)))
      ?? options.messages.findLast(message => message.role === 'user');
    const current = textOf(input);
    const results = options.messages.slice(options.messages.lastIndexOf(input) + 1).filter(message => message.role === 'tool');
    const action = options.sessionId.startsWith('soyo-action-');
    const report = current.startsWith('【我自己交代出去的事回来了');
    calls.push({ session: options.sessionId, current, results: results.map(textOf), tools: (options.tools ?? []).map(t => t.name) });
    if (cognition) {
      assert(action && calls.at(-1).tools.includes('soyo_memory'));
      const prompt = options.messages.filter(m => m.role === 'user').map(textOf).join('\n');
      const healthy = prompt.includes('fixture-roll-apply');
      if (healthy && !options.messages.some(m => m.role === 'tool')) {
        const batch_id = prompt.match(/"batch_id":"([a-f0-9]{64})"/)?.[1];
        assert(batch_id);
        yield { type: 'tool-call-delta', index: 0, id: 'fixture-settle', name: 'soyo_memory',
          argumentsDelta: JSON.stringify({ action: 'cognition_apply', batch_id, payload: '{"entries":[]}' }) };
        yield { type: 'finish', reason: { kind: 'tool-calls' } }; return;
      }
      yield { type: 'text-delta', index: 0, text: healthy ? 'Batch applied.' : 'Hello, I am an assistant.' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    if (drawing && /^【本轮唯一当前输入】\[[^\]]+\] \[图片（未解析）\]/.test(current)) {
      waitForStandalonePhoto?.();
      await delay(20000, null, { signal: options.signal });
      yield { type: 'text-delta', index: 0, text: 'Unrequested photo description.' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    if (drawing && current.includes('FIXTURE_IMAGE_LEAD')) {
      assert(input.content.some(block => block.type === 'image'), 'the new turn must retain the earlier reference image');
      yield { type: 'text-delta', index: 0, text: 'Referenced the photo.' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    if (drawing && /FIXTURE_DRAW_OLD|重新弄啦/.test(current)) {
      const revised = current.includes('重新弄啦');
      const names = ['soyo_think', 'soyo_draw_image', 'soyo_attach_image'];
      if (results.length === names.length) {
        yield { type: 'text-delta', index: 0, text: revised ? 'Revised image.' : 'Stale image.' };
        yield { type: 'finish', reason: { kind: 'stop' } }; return;
      }
      if (results.length === 1) yield { type: 'text-delta', index: 0, text: '我来画。' };
      const args = [{ thought: 'Plan fixture drawing.' }, { prompt: revised ? 'corrected drawing' : 'old drawing' },
        { path: results.length === 2 ? JSON.parse(textOf(results[1])).path : '' }][results.length];
      yield { type: 'tool-call-delta', index: results.length === 1 ? 1 : 0, id: 'fixture-draw-' + calls.length,
        name: names[results.length], argumentsDelta: JSON.stringify(args) };
      yield { type: 'finish', reason: { kind: 'tool-calls' } }; return;
    }
    if (action) {
      await actionGate;
      yield { type: 'text-delta', index: 0, text: 'FIXTURE_ACTION_REPORT: bounded no-effect task completed.' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    if (current.startsWith('【我自己想开个话题】')) {
      assert.equal(options.tools?.length ?? 0, 0);
      yield { type: 'text-delta', index: 0, text: 'What song have you had on repeat lately?' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    if (current.includes('FIXTURE_SOCIAL_STICKER')) {
      assert.equal(options.tools?.length ?? 0, 0);
      yield { type: 'text-delta', index: 0, text: 'A group reply.\n[sticker:tea]' };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    const delegate = current.includes('FIXTURE_DELEGATE') && !report;
    const toolError = current.includes('FIXTURE_TOOL_ERROR');
    const noFinal = current.includes('FIXTURE_NO_FINAL');
    const reasoning = current.includes('FIXTURE_REASONING');
    const recallImage = current.includes('FIXTURE_IMAGE_RECALL');
    if (current.includes('FIXTURE_DIRECT_CHAT')) {
      assert.match(options.messages.filter(message => message.role === 'system').map(textOf).join('\n'), /直接说自然的最终正文/);
      yield { type: 'text-delta', index: 0, text: normalFinal };
      yield { type: 'finish', reason: { kind: 'stop' } }; return;
    }
    const scripted = [['soyo_think', { thought: toolError ? 'x'.repeat(400) : 'Internal fixture decision.' }]];
    if (recallImage) {
      scripted.push(['soyo_recall_images', { message_id: 'fixture-old-image' }]);
      const receipt = results.map(textOf).find(text => text.includes('"items"'));
      if (receipt) {
        const path = JSON.parse(receipt).items?.[0]?.path;
        assert(path, 'recall must materialize the actual scoped source');
        scripted.push(['read_image', { file_path: path }]);
      }
    }
    if (delegate) scripted.push(['soyo_action_brain', { objective: 'FIXTURE_ACTION: no-effect report only; no tools or QQ sends.' }]);
    if (results.length < scripted.length) {
      const [name, args] = scripted[results.length];
      let index = 0;
      if (reasoning) yield { type: 'reasoning-delta', index: index++, text: 'PRIVATE_REASONING_BLOCK' };
      yield { type: 'text-delta', index: index++, text: 'NORMAL_PRE_TOOL: 我去看看，等我一下。think 是普通引用。' };
      yield { type: 'tool-call-delta', index, id: 'final-only-' + calls.length, name, argumentsDelta: JSON.stringify(args) };
      yield { type: 'finish', reason: { kind: 'tool-calls' } }; return;
    }
    if (toolError) throw Error('Intentional fixture model failure after an actual tool error');
    if (noFinal) { yield { type: 'finish', reason: { kind: 'max-tokens' } }; return; }
    yield { type: 'text-delta', index: 0, text: report ? 'FIXTURE_RESULT_FINAL' : delegate ? 'FIXTURE_STAGE_FINAL'
      : reasoning ? 'FIXTURE_REASONING_FINAL' : normalFinal };
    yield { type: 'finish', reason: { kind: 'stop' } };
  }
}
function request(path, body = {}) {
  return new Promise((resolve, reject) => {
    const endpoint = config.host_url ? { hostname: '127.0.0.1', port: new URL(config.host_url).port } : { socketPath: config.host_socket };
    const req = http.request({ ...endpoint, path, method: 'POST', headers: {
      Authorization: 'Bearer ' + config.host_key, 'Content-Type': 'application/json',
    } }, res => { let text = ''; res.on('data', b => { text += b; }); res.on('end', () => {
      try { assert.equal(res.statusCode, 200, text); resolve(JSON.parse(text)); } catch (error) { reject(error); }
    }); });
    req.setTimeout(15000, () => req.destroy(Error('Fixture HTTP request timed out')));
    req.on('error', reject); req.end(JSON.stringify(body));
  });
}
async function until(observe) {
  const end = Date.now() + 30000;
  while (Date.now() < end) { const result = await observe(); if (result) return result; await delay(25); }
  throw Error('Probe timed out; see trace.json in ' + root);
}
async function jobs() {
  return Promise.all((await readdir(join(config.native_root, 'jobs'))).filter(n => /^[a-f0-9]{64}\.json$/.test(n))
    .map(async n => JSON.parse(await readFile(join(config.native_root, 'jobs', n), 'utf8'))));
}
async function outboxWithCount(expected) {
  // A completed JSON file becomes visible at rename, before directory fsync
  // and the in-memory ready index settle. Observe the actual outbox contract,
  // not that narrower filesystem window, without weakening the exact count.
  return until(async () => {
    const items = (await request('/outbox')).items;
    assert(items.length <= expected, 'unexpected duplicate or extra publication');
    return items.length === expected ? items : null;
  });
}
async function submit(marker, expectedState = 'complete', extra = {}) {
  const accepted = await request('/inbound', { envelope: { account_id: config.account_id, route_id: 'qq-private-100001',
    target_id: '100001', sender_id: '100001', message_type: 'private', event_id: marker,
    occurred_at: Date.now() / 1000, text: marker + ': synthetic isolated owner input.', ...extra } });
  assert.equal(accepted.kind, 'accepted');
  const row = await until(async () => {
    const row = (await jobs()).find(row => row.key === accepted.key);
    return ['complete', 'failed', 'suppressed'].includes(row?.state) ? row : null;
  });
  assert.equal(row.state, expectedState, JSON.stringify({ marker, reason: row.reason, upstream_error: row.upstream_error }));
  assert.equal(row.probe, false, '/probe bypasses the old progress bug; use real inbound admission');
  return row;
}
async function runProbe() {
  for (const [name, settings] of specs) { const module = await load(name); await ctx.plugin(module.default ?? module, settings ?? {}); }
  assert(ctx.attachments, 'native attachment storage must actually be mounted');
  ctx.llm.registerAdapter(['final-only-fixture'], new Fixture());
   ctx.on('session/event', (session, event) => events.push({ session: session.id, ...event }), { global: true });
  // Omit unused startup-only UI/settings dependencies, not the critical boundary.
  const qq = await import(pathToFileURL(join(root, 'host/qq-native.mjs')).href);
  let roller;
  if (cognition) {
    // Drive only the clock by hand. Keep the real Host, queue, report callback,
    // memory subprocess and on-disk batch state in the path.
    const { CognitionRoller } = await import(pathToFileURL(join(root, 'host/cognition-roller.mjs')).href);
    CognitionRoller.prototype.start = function () { roller = this; };
  }
  await qq.apply(ctx, { configFile });
  const ownerRoute = { route_id: 'qq-private-100001', target_id: '100001', message_type: 'private', name: 'Synthetic owner' };
  await request('/routes', { routes: [ownerRoute] });
  const [ownerScene] = JSON.parse(await readFile(join(config.native_root, 'scenes.json'), 'utf8'));
  if (cognition) {
    const call = (action, args = {}) => roller.memory({ ...ownerRoute, sender_id: ownerRoute.target_id, action, ...args });
    for (const id of ['first', 'second']) await call('context', { event_id: id, text: id, occurred_at: Date.now() / 1000 });
    assert.equal((await call('cognition_due')).state, 'due');
    await roller.tick();
    assert.equal(roller.brains.tasks.size, 0);
    await request('/sync', { live: true });
    await roller.tick();
    const [task] = roller.brains.tasks.values();
    assert(task && task.purpose === 'cognition');
    await until(() => task.handover === 'memory_failed');
    assert.equal(task.state, 'completed');
    assert.equal(task.native_observations.tool_calls, 0);
    const status = await call('cognition_status', { batch_id: task.cognition_batch.batch_id });
    assert.equal(status.task_id, task.id);
    assert.equal(status.attempts, 1);
    assert.equal(status.state, 'failed');
    assert.equal(status.last_error, 'rolled-task-without-apply');
    for (let i = 0; i < 10; i++) await roller.tick();
    assert.equal((await call('cognition_due')).reason, 'retry-backoff');
    assert.equal(roller.brains.tasks.size, 1);
    assert.equal(calls.length, 1);
    const group = { route_id: 'qq-group-200002', target_id: '200002', message_type: 'group', name: 'Synthetic group' };
    await request('/routes', { routes: [ownerRoute, group] });
    for (const id of ['first', 'second']) await call('context', { ...group, sender_id: '100002', event_id: id,
      text: 'fixture-roll-apply ' + id, occurred_at: Date.now() / 1000 });
    await request('/sync', { live: false });
    await roller.tick();
    assert.equal(roller.brains.tasks.size, 1);
    await request('/sync', { live: true });
    await roller.tick();
    const applied = [...roller.brains.tasks.values()].find(t => t.actor.route_id === group.route_id);
    assert(applied);
    await until(() => applied.handover === 'memory_applied');
    assert.equal(applied.cognition_result.attempts, 1);
    assert.equal((await call('cognition_due', group)).state, 'not_due');
    assert.equal((await call('cognition_due')).reason, 'retry-backoff');
    assert.equal((await request('/outbox')).items.length, 0);
    console.log(JSON.stringify({ text_without_apply: true, consecutive_ticks: 10, failed_batch_turns: 1,
      offline_suspended: true, other_scene_applied: true,
      external_model_calls: 0, qq_writer_installed: false }));
    return;
  }
  await request('/sync', { live: true });
  const warmOwner = await until(() => ctx.agents.get(ownerScene.session_id));
  assert.equal(warmOwner.inbox.hasPending, false);
  assert.equal(calls.length, 0, 'opening the configured owner scene may not run a model');
  assert.equal((await request('/outbox')).items.length, 0);
  if (drawing) {
    const png = join(config.media_root, 'drawing-reference.png');
    await writeFile(png, Buffer.from(pngBytes, 'base64'), { mode: 0o600 });
    const prepare = spawnSync(python, ['-B', '-c',
      'import sys,json;sys.path.insert(0,sys.argv[1]);from soyo.qq import media_cache;c=json.load(open(sys.argv[2]));media_cache.record(c,"drawing-reference","image",{"path":sys.argv[3],"media_type":"image/png","name":"ref.png"})',
      core, configFile, png], { encoding: 'utf8' });
    assert.equal(prepare.status, 0, prepare.stderr);
    const photoStarted = new Promise(resolve => { waitForStandalonePhoto = resolve; });
    const photoTime = Date.now() / 1000;
    const photo = await request('/inbound', { envelope: { ...ownerRoute, account_id: config.account_id,
      sender_id: ownerRoute.target_id, occurred_at: photoTime, event_id: 'drawing-reference',
      text: '[图片（未解析）]', media: [{ kind: 'image', ref: 'drawing-reference', placeholder: '[图片（未解析）]' }] } });
    await Promise.race([photoStarted, delay(20000, null, { ref: false }).then(() => { throw Error('Photo turn did not start'); })]);
    const lead = await request('/inbound', { envelope: { ...ownerRoute, account_id: config.account_id,
      sender_id: ownerRoute.target_id, occurred_at: photoTime + 7, event_id: 'photo-instruction',
      text: '画个同风格的图 FIXTURE_IMAGE_LEAD' } });
    const photoDeadline = Date.now() + 12000;
    await until(async () => {
      assert(Date.now() < photoDeadline, 'drawing instruction should bypass the in-flight image-only turn');
      return (await jobs()).find(job => job.key === lead.key && job.publication?.text === 'Referenced the photo.');
    });
    assert.equal((await jobs()).find(job => job.key === photo.key).state, 'superseded');
    const original = await request('/inbound', { envelope: { ...ownerRoute, account_id: config.account_id,
      sender_id: ownerRoute.target_id, occurred_at: Date.now() / 1000, event_id: 'old-drawing', text: 'FIXTURE_DRAW_OLD' } });
    await until(() => oldRequest);
    const revision = await request('/inbound', { envelope: { ...ownerRoute, account_id: config.account_id,
      sender_id: ownerRoute.target_id, occurred_at: Date.now() / 1000, event_id: 'revised-drawing',
      text: '重新弄啦，把标题换成 Fixture Poster，去掉右下角的星星。' } });
    const deadline = AbortSignal.timeout(3000);
    while (!oldRequest.destroyed && !deadline.aborted) await delay(15);
    assert(oldRequest.destroyed, 'a same-owner correction must cancel the open HTTP draw before the old provider responds');
    const done = await until(async () => (await jobs()).find(job => job.key === revision.key && job.state === 'complete'));
    assert.equal(done.publication.text, 'Revised image.');
    assert(done.publication.attachment);
    assert.deepEqual(providerBodies, ['old drawing', 'corrected drawing']);
    assert.equal((await jobs()).find(job => job.key === original.key).state, 'superseded');
    assert((await request('/outbox')).items.every(item => !item.covers_event_ids.includes('old-drawing')));
    console.log(JSON.stringify({ standalone_photo_superseded_with_reference: true,
      drawing_correction_aborts_provider: true, replaces_stale_outbox: true }));
    return;
  }
  const ordinary = await submit('FIXTURE_NORMAL');
  assert.equal(ordinary.session_id, warmOwner.id);
  assert.equal(ordinary.agent_open_ms, 0);
  assert.equal(ordinary.publication.text, normalFinal, 'Do not filter normal final text by thought-like keywords');
   assert.equal((await outboxWithCount(2)).length, 2, 'normal speech before tools is a separate publication');
  const separated = await submit('FIXTURE_REASONING');
  assert.equal(separated.publication.text, 'FIXTURE_REASONING_FINAL');
  const toolError = await submit('FIXTURE_TOOL_ERROR', 'suppressed');
  assert.equal(toolError.reason, 'error');
  assert(!toolError.publication);
  const noFinal = await submit('FIXTURE_NO_FINAL', 'suppressed');
  assert.equal(noFinal.reason, 'max-tokens');
  assert(!noFinal.publication, 'Never fall back to a previous assistant text when no final exists');
   assert.equal((await outboxWithCount(6)).length, 6, 'completed earlier speech stays valid even when later work fails');
  assert(events.some(e => e.type === 'tool/result' && e.data.message.isError), 'The tool error must actually execute');
  const stage = await submit('FIXTURE_DELEGATE');
  assert.equal(stage.publication.text, 'FIXTURE_STAGE_FINAL');
  assert(calls.some(c => c.results.some(value => value.includes('"execution_state":"queued"'))), 'Actual immediate queue acceptance');
  assert(!calls.some(c => c.current.includes('【我自己交代出去的事回来了')), 'Stage final must settle before the gated action returns');
  releaseAction();
  const followup = await until(async () => (await jobs()).find(row => row.origin_job_key === stage.key && row.internal_source === 'action-report' && row.state === 'complete'));
  assert.equal(followup.publication.text, 'FIXTURE_RESULT_FINAL');
   const all = await jobs(), outbox = await outboxWithCount(11);
  assert.equal(all.filter(j => j.internal_source === 'role-progress').length, 0, 'do not revive the old untyped progress path');
  assert.equal(outbox.length, 11);
  assert.equal(new Set(outbox.map(p => p.publication_id)).size, 11);
  assert(outbox.every(p => !/PRIVATE_REASONING_BLOCK/.test(p.text)));
  assert.equal(outbox.filter(p => p.publication_id.startsWith('qq-stage-')).length, 7);
  assert(events.some(e => e.type === 'assistant/message' && e.data.message.content.some(b => b.type === 'tool-call') && textOf(e.data.message).includes('NORMAL_PRE_TOOL')));
  assert(events.some(e => e.type === 'assistant/message' && e.data.message.content.some(b => b.type === 'reasoning')));
  const stagePublication = outbox.find(p => p.publication_id.startsWith('qq-stage-'));
  const permit={publication_id:stagePublication.publication_id,attempt_id:stagePublication.attempt_id,part_index:0};
  assert.equal((await request('/v1/channels/qq/outbox/authorize',permit)).kind,'accepted');
  assert.equal((await request('/v1/channels/qq/outbox/authorize',permit)).kind,'duplicate');
  const png = join(config.media_root, 'old-fixture.png');
  // Valid RGBA/CRC fixture: magic bytes alone are not enough for native sharp admission.
  await writeFile(png, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==', 'base64'), { mode: 0o600 });
  const prepare = spawnSync(python, ['-B','-c',
    'import sys,json,time;sys.path.insert(0,sys.argv[1]);from soyo.qq import native_memory,media_cache;from soyo.platform import protect;c=json.load(open(sys.argv[2]));protect(sys.argv[3]);media_cache.record(c,"fixture-old-ref","image",{"path":sys.argv[3],"media_type":"image/png","name":"old.png"});native_memory.record(c,{"route_id":"qq-private-100001","event_id":"fixture-old-image","sender_id":"100001","target_id":"100001","message_type":"private","occurred_at":time.time()-7200,"text":"an old scoped source","media":[{"kind":"image","ref":"fixture-old-ref"}]})',
    core, configFile, png], { encoding:'utf8' });
  assert.equal(prepare.status,0,prepare.stderr);
  const materialized = spawnSync(python, ['-B', config.media_script, configFile], {
    env: workerEnvironment(), input: JSON.stringify({ media: [{kind:'image',ref:'invalid-first-reference'},{kind:'image',ref:'fixture-old-ref'}] }), encoding:'utf8' });
  assert.equal(materialized.status,0,materialized.stderr);
  assert.equal(JSON.parse(materialized.stdout).items[0]?.source_index,1,materialized.stdout);
  await ctx.attachments.saveImages([{ data: await readFile(png), mediaType:'image/png', name:'old-fixture.png' }]);
  const quoted = await submit('FIXTURE_IMAGE_QUOTE','complete',{reply_to:'fixture-old-image',media:[{kind:'image',ref:'invalid-first-reference'}]});
  const quotedCall = calls.find(call => call.current.includes('FIXTURE_IMAGE_QUOTE'));
  assert.match(quotedCall.current, /本轮引用的消息/, 'a failed first image must not relabel the old quoted image as current');
  const beforeRead=events.filter(e=>e.type==='tool/result'&&e.data.message.isError).length;
  const recalled = await submit('FIXTURE_IMAGE_RECALL');
  assert(recalled.admitted_image_paths.includes(png), 'delegation must retain the same admitted old-image capability');
  assert(calls.some(c=>c.current.includes('FIXTURE_IMAGE_RECALL')&&c.results.some(t=>t.includes('old-fixture.png'))));
  assert.equal(events.filter(e=>e.type==='tool/result'&&e.data.message.isError).length,beforeRead,'read_image must accept the retrieved original');
  const cancel = await request('/inbound',{envelope:{account_id:config.account_id,route_id:'qq-private-100001',
    target_id:'100001',sender_id:'100001',message_type:'private',event_id:'FIXTURE_STOP',occurred_at:Date.now()/1000,text:'/stop'}});
  await until(async()=>(await jobs()).find(j=>j.key===cancel.key&&j.state==='cancelled'));
  assert.equal((await request('/outbox')).items.length,0,'cancellation removes queued stages and finals');
  const unused=outbox.filter(p=>p.publication_id.startsWith('qq-stage-')).at(-1);
  assert.equal((await request('/v1/channels/qq/outbox/authorize',{publication_id:unused.publication_id,attempt_id:unused.attempt_id,part_index:0})).kind,'reject');
  const group = { route_id: 'qq-group-200001', target_id: '200001', message_type: 'group', name: 'Synthetic group', members: ['100001', '100002'] };
  await request('/routes', { routes: [ownerRoute, group] });
  const routeEpoch = await readFile(join(config.native_root, 'scenes.json'), 'utf8');
  assert.equal((await request('/routes', { routes: [{ ...group, members: ['100002', '100001'] }, ownerRoute], refresh: true })).kind, 'accepted');
  assert.equal(await readFile(join(config.native_root, 'scenes.json'), 'utf8'), routeEpoch);
  const directPrivate = await submit('FIXTURE_DIRECT_CHAT_PRIVATE');
  const directGroup = await submit('FIXTURE_DIRECT_CHAT_GROUP', 'complete', { route_id: group.route_id,
    message_type: group.message_type, target_id: group.target_id, mentioned_account_ids: [config.account_id] });
  for (const [marker, job] of [['FIXTURE_DIRECT_CHAT_PRIVATE', directPrivate], ['FIXTURE_DIRECT_CHAT_GROUP', directGroup]]) {
    assert.equal(calls.filter(call => call.current.includes(marker)).length, 1);
    assert.equal(job.tool_calls, 0);
    assert.equal(job.protocol_warning, undefined);
    assert.equal(job.publication.text, normalFinal);
    const outputs = (await request('/outbox')).items.filter(item => item.covers_event_ids.includes(marker));
    assert.deepEqual(outputs.map(item => item.publication_id), [job.publication.publication_id]);
  }
  const topicRequest = { target_id: group.target_id, occurrence_id: 'group-probe' };
  // A completed publication can precede the scheduler's finally block.
  // Only a busy rejection is safe to retry, with the same occurrence id.
  const topic = await until(async () => {
    const result = await request('/v1/channels/qq/group-topic', topicRequest);
    return result.kind === 'retry' && result.reason === 'scene_busy' ? null : result;
  });
  assert.equal(topic.kind, 'accepted');
  assert.deepEqual(await request('/v1/channels/qq/group-topic', topicRequest), { kind: 'duplicate', key: topic.key });
  const opener = await until(async () => (await jobs()).find(job => job.key === topic.key && job.publication));
  assert.equal(opener.publication.reply_to, undefined);
  assert.equal(opener.session_id, directGroup.session_id);
  const receipt = { publication_id: opener.publication.publication_id, attempt_id: opener.publication.attempt_id,
    status: 'platform_accepted', platform_message_id: '800001' };
  assert.equal((await request('/receipt', { publication_id: receipt.publication_id, receipt })).kind, 'accepted');
  const { GroupConversation } = await import(pathToFileURL(join(root, 'host/group-conversation.mjs')).href);
  const groupConversation = new GroupConversation(config);
  const now = Date.now();
  groupConversation.receipt(opener.publication, receipt, now - 7 * 60_000, true);
  const lateAnswer = { ...opener.envelope, sender_id: '100002', text: '有啊', occurred_at: now / 1000 };
  assert.equal(groupConversation.wake(lateAnswer, false, now), 'continuation');
  assert.equal(groupConversation.wake({ ...lateAnswer, mentioned_account_ids: ['100003'] }, false, now), null);
  // Cross the real worker/Host socket with a short, unmentioned OneBot frame.
  // The external platform and model remain fixtures.
  const marker = 'FIXTURE_DIRECT_CHAT_CONTINUATION';
  const sendFrame = `
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from soyo.qq.contracts import ChannelRoute
from soyo.qq.native_memory import record
from soyo.qq.runtime import NativeHost
from soyo.qq.service import ChannelConfig, SoyoQQChannel
c = json.load(open(sys.argv[2]))
route = ChannelRoute('qq-group-200001', 'group', '200001', c['account_id'], frozenset({'100002'}))
event = {'post_type': 'message', 'message_type': 'group', 'self_id': c['account_id'], 'group_id': 200001,
         'user_id': 100002, 'message_id': sys.argv[3], 'time': time.time(),
         'message': [{'type': 'text', 'data': {'text': '有啊'}}]}
host = NativeHost(c)
try:
    with SoyoQQChannel(config=ChannelConfig(c['account_id'], social_group_ids=('200001',)), routes=[route],
                       data_root=Path(c['native_root']) / 'worker-probe') as channel:
        assert channel.ingest_onebot_event(event).accepted
        assert channel.submit_pending_inbound(host, record_fn=lambda value: record(c, value)) == 1
finally:
    host.client.close()
`;
  await promisify(execFile)(python, ['-B', '-c', sendFrame, core, configFile, marker]);
  const continuation = await until(async () => (await jobs()).find(job => job.envelope.event_id === marker && job.publication));
  assert.equal(continuation.group_wake, 'continuation');
  assert.equal(continuation.session_id, opener.session_id);
  assert.equal(continuation.tool_calls, 0);
  const sticker = await submit('FIXTURE_SOCIAL_STICKER', 'suppressed', { route_id: group.route_id,
    message_type: group.message_type, target_id: group.target_id, sender_id: '100001', text: 'Fixturebot, play a sticker.' });
  assert.equal(sticker.reason, 'GROUP_SOCIAL_TEXT_ONLY');
  assert.equal(sticker.publication, undefined);
  const pendingGroup = { route_id: 'qq-group-200002', target_id: '200002', message_type: 'group', name: 'Pending group' };
  await request('/routes', { routes: [{ route_id: 'qq-private-100001', target_id: '100001', message_type: 'private' }, group, pendingGroup] });
  const scenes = JSON.parse(await readFile(join(config.native_root, 'scenes.json'), 'utf8'));
  const pendingId = scenes.find(scene => scene.route_id === pendingGroup.route_id).session_id;
  const baseline = calls.length;
  for (const [i, input] of [{ text: 'Hello' }, { text: 'Fixturebot, hello' }, { reply_to: '800001' },
    { mentioned_account_ids: ['100002'] }].entries()) {
    const event = { ...pendingGroup, account_id: config.account_id, sender_id: '100001', event_id: `passive-${i}`,
      text: 'Hello', occurred_at: Date.now() / 1000, ...input };
    assert.equal((await request('/inbound', { envelope: event })).kind, 'reject');
  }
  assert.equal((await request('/v1/channels/qq/group-topic', { target_id: pendingGroup.target_id, occurrence_id: 'disabled' })).kind, 'reject');
  assert.equal(calls.length, baseline);
  const pending = createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text: 'Interrupted pending input' }] });
  const writer = await ctx.sessionPersistence.open(pendingId, 'write');
  try {
    const stored = await writer.read(0);
    const session = Session.create(pendingId, stored.events, writer.header, writer.inheritedEventCount);
    session.append('agent/inbox/spliced', { target: 'next-turn', start: 0, inserted: [pending] });
    await writer.append(session.snapshotEvents(stored.events.length));
    await writer.flush();
  } finally { await writer.close(); }
  const blocked = await submit('FIXTURE_PENDING_COLD', 'failed', { route_id: pendingGroup.route_id,
    message_type: pendingGroup.message_type, target_id: pendingGroup.target_id, mentioned_account_ids: [config.account_id] });
  assert.equal(blocked.reason, 'QQ_PENDING_INPUT');
  assert(!ctx.agents.get(pendingId));
  assert(!calls.some(call => call.session === pendingId));
  const observed = await ctx.sessionQuery.observeSession(pendingId);
  try { assert.deepEqual(observed.projections.values.inbox['next-turn'].map(message => message.id), [pending.id]); }
  finally { observed[Symbol.dispose](); }
  const result = { normal_final_unchanged: true, intermediate_text_retained_in_session: true, intermediate_publications: 7,
    reasoning_text_tool_case: true, tool_error_suppressed: true, missing_final_suppressed: true,
    asynchronous_stage_final: true, action_report_final: true, outbox_finals: 4, unique_publications:outbox.length,
    unique_stage_identities:true, queued_stage_cancelled:true, quoted_old_image_materialized:true,
    failed_image_source_index_preserved:true, old_image_recall_and_native_read:true,
       direct_chat_one_request: ['private', 'group'], cold_pending_input_preserved: true,
       default_group_rejects_passive_and_topic: true, group_opener_and_unmentioned_followup: true, owner_warmup_without_inference: true };
  await writeFile(join(root, 'evidence.json'), JSON.stringify(result, null, 2), { mode: 0o600 });
  console.log(JSON.stringify({ root, ...result, external_model_calls: 0, qq_writer_installed: false }));
}
try {
  await runProbe();
} finally {
  if (drawing) {
    drawingProvider.closeAllConnections();
    drawingProvider.close();
  }
  await writeFile(join(root, 'trace.json'), JSON.stringify({ calls, events }, null, 2), { mode: 0o600 });
  releaseAction(); await ctx.fiber.dispose();
}
