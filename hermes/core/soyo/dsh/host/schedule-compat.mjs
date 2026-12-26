// SPDX-License-Identifier: MIT
const selectors = { after_seconds: 'after', at: 'at', every_seconds: 'every', daily: 'daily',
  weekly: 'weekly', cron: 'cron', rrule: 'rrule' };

function scheduleTiming(input) {
  const fields = Object.keys(selectors).filter(key => input[key] !== undefined);
  if (input.timing && !fields.length) return input.timing;
  if (!input.timing && fields.length === 1) {
    const [key] = fields;
    return { kind: selectors[key], [key]: input[key] };
  }
  if (input.timing || fields.length) throw Error('Expected a single Schedule timing');
}

export function createSessionSchedule(schedule, sessionId, request, signal) {
  if (typeof schedule.edit !== 'function') return schedule.create(sessionId, request, signal);
  const { title, prompt } = request;
  return schedule.create({ title: title || '提醒', prompt, timing: scheduleTiming(request),
    target: { kind: 'session', sessionId } }, sessionId, signal);
}

export function scheduleSession(row) {
  return row.target?.kind === 'session' ? row.target.sessionId : row.sessionId;
}

export async function manageSessionSchedule(schedule, sessionId, method, params, signal) {
  if (method === 'create') return createSessionSchedule(schedule, sessionId, params, signal);
  if (typeof schedule.edit !== 'function') {
    if (method === 'list') return { schedules: await schedule.list({ sessionId }) };
    if (method === 'delete') return schedule.delete({ sessionId, id: params.id }, signal);
    return schedule.update({ ...params, sessionId }, signal);
  }
  const entries = (await schedule.catalog()).filter(row => scheduleSession(row) === sessionId);
  if (method === 'list') return { schedules: entries };
  const entry = entries.find(row => row.id === params.id);
  if (!entry) return { id: params.id, code: 'schedule_not_found' };
  const request = { id: entry.id, action: method, expectedUpdatedAt: entry.updatedAt ?? null };
  if (method === 'update') {
    const patch = params.patch ?? params;
    const timing = scheduleTiming(patch);
    request.patch = Object.fromEntries(Object.entries({ title: patch.title, prompt: patch.prompt,
      timing, active: patch.active }).filter(([, value]) => value !== undefined));
  }
  return schedule.edit(request, sessionId, signal);
}
