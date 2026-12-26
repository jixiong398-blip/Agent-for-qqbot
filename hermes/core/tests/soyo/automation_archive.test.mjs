// SPDX-License-Identifier: MIT
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, readFile, readdir, utimes, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { archiveOldRuns, archivedOccurrence, reconcileQueuedRuns } from '../../soyo/dsh/host/automation-receipts.mjs';

test('only settled, correctly bound ledgers move; a stale queued run still accepts its exact receipt', async t => {
  const root = await mkdtemp(join(tmpdir(), 'ledger-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const runs = join(root, 'runs'), archive = join(root, 'archive'), now = Date.now();
  const bucket = join(archive, new Date(now).toISOString().slice(0, 7));
  await mkdir(runs); await mkdir(bucket, { recursive: true });
  const pub = { kind: 'message', publication_id: 'fixture', attempt_id: 'attempt' };
  const id = n => String(n).repeat(64), path = n => join(runs, id(n) + '.json');
  const rows = ['completed', 'queued_external', 'unknown', 'effect_started', 'failed', 'running', 'silent', 'blocked'];
  const proof = { ...pub, receipt: { ...pub, status: 'platform_accepted', platform_message_id: 45 } };
  const file = join(root, createHash('sha256').update(JSON.stringify(pub.publication_id)).digest('hex') + '.json');
  await writeFile(file, JSON.stringify(proof), { mode: 0o600 });
  for (const [i, state] of rows.entries()) {
    const work = { id: id(i), state, publication: pub };
    if (i === 4) work.feishu = { state: 'effect_started' };
    if (i === 6) work.id = 'wrong';
    await writeFile(path(i), JSON.stringify(work), { mode: 0o600 });
    await utimes(path(i), 1, 1);
  }
  await writeFile(join(bucket, id(7) + '.json'), 'prior archive');
  if (process.platform === 'win32') {
    process.env.SOYO_PYTHON ||= 'python';
    process.env.SOYO_WORKER_ROOT ||= fileURLToPath(new URL('../../', import.meta.url));
    execFileSync(process.env.SOYO_PYTHON, ['-B', '-c',
      'import sys;from soyo.platform import protect;[protect(p) for p in sys.argv[1:]]', file, ...rows.map((_, i) => path(i))],
    { cwd: process.env.SOYO_WORKER_ROOT, windowsHide: true });
  }
  assert.equal(await archiveOldRuns(runs, archive, { now }), 1);
  assert.equal(await archiveOldRuns(runs, archive, { now }), 0);
  assert.equal(await archivedOccurrence(archive, id(0)), true);
  assert.equal(await archivedOccurrence(archive, id(1)), false);
  await mkdir(join(archive, '200001'));
  await writeFile(join(archive, '200001', id(8) + '.json'), 'prior generation');
  assert.equal(await archivedOccurrence(archive, id(8)), true);
  assert.equal(await readFile(join(bucket, id(7) + '.json'), 'utf8'), 'prior archive');
  assert.equal((await readdir(runs)).length, 7);
  const saved = [];
  const result = await reconcileQueuedRuns(runs, root, async work => saved.push(work), { since: 0 });
  assert.deepEqual(result.changed, [id(1)]);
  assert.equal(saved[0].state, 'completed');
  assert.equal(result.side_effects_replayed, false);
});
