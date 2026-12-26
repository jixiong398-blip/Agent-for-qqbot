// SPDX-License-Identifier: MIT
// Group participation is scoped to deployment-selected routes. Cheap admission
// precedes the character turn; the character can still choose to stay quiet.
import { platformMessageIdentity } from './automation-receipts.mjs';

const MINUTE = 60000;
const TOPIC_INTERVAL = 8 * 60 * MINUTE;
const THREAD_WINDOW = 2 * MINUTE;
const TOPIC_REPLY_WINDOW = 10 * MINUTE;
const RECENT_EVENT = 2 * MINUTE;
const TOPIC_QUIET = 15 * MINUTE;
const BETWEEN_GROUP_TOPICS = 10 * MINUTE;

export class GroupConversation {
  constructor(config) {
    this.accountId = config.account_id;
    this.names = [config.character_name, ...(config.qq_social_call_names ?? [])]
      .filter(Boolean).map(name => name.toLowerCase());
    this.routes = new Map((config.qq_social_group_ids ?? []).map(group => [String(group), {
      lastActivity: Date.now(), lastAmbient: 0, lastTopic: 0, lastDelivery: 0, lastTopicDelivery: 0, receipts: new Map(),
    }]));
    this.lastAutomaticTopic = 0;
    if (this.routes.size) this.localHour = new Intl.DateTimeFormat('en', {
      timeZone: config.time_zone ?? 'UTC', hour: '2-digit', hourCycle: 'h23',
    });
  }

  state(target) { return this.routes.get(String(target)); }

  receipt(publication, receipt, at, topic = false) {
    if (publication?.target?.type !== 'group' || receipt?.status !== 'platform_accepted') return;
    const state = this.state(publication.target.id);
    if (!state) return;
    const parts = Array.isArray(receipt.response?.parts) ? receipt.response.parts : [];
    const ids = [receipt.platform_message_id, ...parts
      .filter(part => part?.status === 'platform_accepted').map(part => part.platform_message_id)];
    for (const id of ids.filter(platformMessageIdentity)) state.receipts.set(String(id), at);
    state.lastDelivery = Math.max(state.lastDelivery, at);
    if (topic) state.lastTopicDelivery = Math.max(state.lastTopicDelivery, at);
    if (state.receipts.size > 128) {
      const oldest = [...state.receipts.entries()].sort((a, b) => a[1] - b[1]).slice(0, state.receipts.size - 128);
      for (const [id] of oldest) state.receipts.delete(id);
    }
  }

  admitted(job) {
    const state = this.state(job.envelope.target_id);
    if (!state || job.probe || !Number.isFinite(job.admitted_at)) return;
    if (job.group_wake === 'topic') {
      state.lastTopic = Math.max(state.lastTopic, job.admitted_at);
      if (job.topic_automatic) this.lastAutomaticTopic = Math.max(this.lastAutomaticTopic, job.admitted_at);
    }
    if (['ambient', 'continuation'].includes(job.group_wake)) state.lastAmbient = Math.max(state.lastAmbient, job.admitted_at);
  }

  wake(envelope, busy, now) {
    const state = this.state(envelope.target_id);
    const age = now - envelope.occurred_at * 1000;
    if (!state || age < -30000 || age > RECENT_EVENT) return null;
    state.lastActivity = now;
    const mentions = Array.isArray(envelope.mentioned_account_ids) ? envelope.mentioned_account_ids : [];
    if (mentions.includes(this.accountId)) return 'mention';
    if (mentions.length) return null;
    if (envelope.reply_to) return state.receipts.has(String(envelope.reply_to)) ? 'reply' : null;
    const text = envelope.text.trim().toLowerCase();
    if (this.names.some(name => text.startsWith(name) && !/^[a-z0-9_]/.test(text.slice(name.length)))) return 'name';
    if (busy || !/\p{L}/u.test(text)) return null;
    const continued = state.lastDelivery && now - state.lastDelivery <= THREAD_WINDOW;
    const openTopic = state.lastTopicDelivery && now - state.lastTopicDelivery <= TOPIC_REPLY_WINDOW;
    if (continued || openTopic) return now - state.lastAmbient >= 15000 ? 'continuation' : null;
    return now - state.lastAmbient >= 90000 && /\p{L}.*\p{L}/su.test(text) ? 'ambient' : null;
  }

  topicReady(target, now) {
    const state = this.state(target);
    return Boolean(state && now - state.lastTopic >= TOPIC_INTERVAL);
  }

  automaticTopicReady(target, now) {
    if (!this.topicReady(target, now) || now - this.lastAutomaticTopic < BETWEEN_GROUP_TOPICS) return false;
    const state = this.state(target);
    const hour = Number(this.localHour.format(now));
    return hour >= 10 && hour < 22 && now - Math.max(state.lastActivity, state.lastDelivery) >= TOPIC_QUIET;
  }
}
