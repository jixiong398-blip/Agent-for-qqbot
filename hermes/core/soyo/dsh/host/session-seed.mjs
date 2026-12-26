// SPDX-License-Identifier: MIT
import { Session } from '@deepseek-ai/dsh-session';

export function titledSessionSeed(ctx, id, meta, title) {
  const { header } = ctx.sessions.prepare(id, { meta });
  // Persist the initial event without announcing a live session. The DSH
  // Agent factory will own store membership and the write lease on resume.
  const seed = Session.create(header.id, [], header);
  seed.append('session/title', { title, source: { kind: 'user' }, messageSeqs: [] });
  return seed;
}
