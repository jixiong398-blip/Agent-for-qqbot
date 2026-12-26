// SPDX-License-Identifier: MIT
// Ordering and attribution for scene media. Pure data in, pure data out, so the
// rules that decide "which picture is the last one" can be tested without a Host.
//
// Why this exists: a group chat sent several pictures with several messages, and
// the Host handed the model one undifferentiated pile. The model then answered a
// question about the newest screenshot by talking about an older PCB photo.
// A picture is only usable if the model knows which message it belongs to and
// how recent it is relative to the current one.

/** Default: pictures older than this are not attached at all. */
export const DEFAULT_MEDIA_WINDOW_SECONDS = 900;
/** Default: how many pictures may be attached to a single turn. */
export const DEFAULT_MEDIA_LIMIT = 4;
// Keep source indexes aligned with native_media.py's eight-source input bound.
const MAX_MEDIA_SOURCES = 8;

/** Stable source classes exposed to the Host and rendered in the media note. */
export const MEDIA_SOURCE = Object.freeze({
  CURRENT: 'current_message',
  BATCH: 'same_batch',
  QUOTE: 'reply_quote',
  EXPLICIT_RECALL: 'explicit_recall',
  NEARBY: 'nearby_message',
  AUTOMATIC_CANDIDATE: 'automatic_candidate',
});

const stamp = value => {
  const result = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(result) ? result : 0;
};

const picture = item => item && ['image', 'mface'].includes(String(item.kind || '').toLowerCase());

const eventIdOf = row => String(row?.event_id ?? row?.message_id ?? row?.message_event_id ?? '').trim();

const sourceIs = (row, ...values) => values.includes(String(row?.source || '').trim().toLowerCase());

const sourceLabel = source => ({
  [MEDIA_SOURCE.CURRENT]: '当前消息图片',
  [MEDIA_SOURCE.BATCH]: '同批输入图片',
  [MEDIA_SOURCE.QUOTE]: '本轮引用的消息图片（reply/quote）',
  [MEDIA_SOURCE.EXPLICIT_RECALL]: 'soyo_recall_images 显式召回图片',
  [MEDIA_SOURCE.NEARBY]: '附近消息图片（更早的消息）',
  [MEDIA_SOURCE.AUTOMATIC_CANDIDATE]: '自动语义候选（未附图）',
}[source] || '其他来源图片');

const legacyFrom = source => ({
  [MEDIA_SOURCE.CURRENT]: 'current',
  [MEDIA_SOURCE.BATCH]: 'batch',
  [MEDIA_SOURCE.QUOTE]: 'quoted',
  [MEDIA_SOURCE.EXPLICIT_RECALL]: 'recalled',
  [MEDIA_SOURCE.NEARBY]: 'recent',
}[source] || 'recalled');

function decorateMedia(row, item, index, source, fallbackEvent = '') {
  const eventId = eventIdOf(row) || String(fallbackEvent || '');
  return {
    ...item,
    source,
    from: legacyFrom(source),
    media_index: Number.isInteger(item?.media_index) ? item.media_index : index,
    message_event_id: eventId,
    occurred_at: row?.occurred_at,
    sender_id: row?.sender_id,
    message_text: row?.text ?? row?.message_text ?? '',
  };
}

function mediaFromRow(row, source, fallbackEvent = '') {
  if (!row || !Array.isArray(row.media)) return [];
  const transcribe = [MEDIA_SOURCE.CURRENT, MEDIA_SOURCE.BATCH, MEDIA_SOURCE.NEARBY].includes(source);
  return row.media.flatMap((item, index) => picture(item) ||
    (transcribe && ['record', 'audio', 'video'].includes(String(item?.kind || '').toLowerCase()))
    ? [decorateMedia(row, item, index, source, fallbackEvent)] : []);
}

function candidateMetadata(row) {
  if (!row || typeof row !== 'object') return null;
  const eventId = eventIdOf(row) || String(row?.event_ids?.[0] || row?.media_sources?.[0]?.message_id || '').trim();
  const rawDescriptors = Array.isArray(row.media_sources) ? row.media_sources
    : Array.isArray(row.media) ? row.media.filter(picture).map((item, index) => ({
      message_id: eventId, media_index: item.media_index ?? index, kind: item.kind,
    })) : [];
  const descriptors = rawDescriptors.filter(item => item && typeof item === 'object').slice(0, 4).map(item => ({
    message_id: String(item.message_id ?? item.event_id ?? eventId ?? '').slice(0, 180),
    media_index: Number.isInteger(item.media_index) ? item.media_index : undefined,
    kind: String(item.kind || '').slice(0, 32),
  }));
  return {
    source: MEDIA_SOURCE.AUTOMATIC_CANDIDATE,
    candidate_only: true,
    materialize: false,
    candidate_id: row.candidate_id,
    event_id: eventId,
    message_id: eventId,
    occurred_at: row.occurred_at,
    sender_id: row.sender_id,
    text: row.text ?? row.message_text ?? '',
    media_sources: descriptors,
  };
}

/**
 * Collect the pictures for one turn in the order they will be attached.
 *
 * The current message's own pictures lead, because they are what triggered the
 * turn. Recent pictures follow newest-first, so "the last image" is the nearest
 * one rather than an arbitrary older one. Anything outside the window is
 * dropped instead of piling in.
 *
 * @param {object} input
 * @param {object} input.envelope - the current event (event_id, occurred_at, sender_id, text)
 * @param {Array} input.batchInputs - admitted inputs for this turn
 * @param {Array} input.recent - recent scene rows from memory
 * @param {boolean} input.internal - internal turns never attach scene media
 * @param {object} input.config - host config (window / limit overrides)
 * `recalled` remains the legacy explicit source argument. Callers using the
 * automatic context path must pass semantic rows as `automaticCandidates`;
 * those rows are returned as `media_candidates` and are never attached.
 *
 * @returns {{ media: Array, dropped: number, media_candidates: Array }}
 */
export function orderSceneMedia({ envelope = {}, batchInputs = [], recent = [], recalled = [], replyContext = {}, automaticCandidates = [], mediaCandidates = [], automaticRecall = false, internal = false, config = {} }) {
  const window = Number(config.qq_media_window_seconds ?? 0) || DEFAULT_MEDIA_WINDOW_SECONDS;
  const configured = Number(config.qq_media_max_images ?? DEFAULT_MEDIA_LIMIT);
  const limit = Number.isFinite(configured) ? Math.max(1, Math.min(40, Math.floor(configured))) : DEFAULT_MEDIA_LIMIT;
  const suppliedCandidates = [...(Array.isArray(automaticCandidates) ? automaticCandidates : []),
    ...(Array.isArray(mediaCandidates) ? mediaCandidates : [])];
  const automaticRows = suppliedCandidates.map(candidateMetadata).filter(Boolean);
  if (internal) return { media: [], dropped: 0, imageLimit: limit, media_candidates: automaticRows };
  const currentEvent = eventIdOf(envelope);
  const currentAt = stamp(envelope.occurred_at);
  const hasBatchInputs = Array.isArray(batchInputs) && batchInputs.length > 0;
  const inputs = hasBatchInputs ? batchInputs : [];
  const currentInputs = inputs.filter(input => eventIdOf(input) && eventIdOf(input) === currentEvent);
  const sameBatchInputs = inputs.filter(input => !currentInputs.includes(input));
  // A direct caller may provide only an envelope rather than a batch. If a
  // batch omitted the envelope event, still make the envelope's own images
  // current instead of silently classifying them as nearby context.
  const currentRows = hasBatchInputs ? (currentInputs.length ? currentInputs : [envelope]) : [];
  const rows = (Array.isArray(recent) ? recent : [])
    .filter(row => row && eventIdOf(row) !== currentEvent)
    .filter(row => !window || Math.abs(stamp(row.occurred_at) - currentAt) < window)
    .sort((a, b) => stamp(a.occurred_at) - stamp(b.occurred_at));
  const currentMedia = currentRows.flatMap((row, index) => mediaFromRow({
    ...envelope, ...row,
    occurred_at: row?.occurred_at ?? envelope.occurred_at,
    sender_id: row?.sender_id ?? envelope.sender_id,
    text: row?.text ?? envelope.text,
  }, MEDIA_SOURCE.CURRENT, currentEvent).map(item => ({ ...item, batch_index: index })));
  const batchMedia = sameBatchInputs.flatMap((row, index) => mediaFromRow(row, MEDIA_SOURCE.BATCH, eventIdOf(row) || currentEvent)
    .map(item => ({ ...item, batch_index: index })));
  const nearbyMedia = [...rows].reverse().flatMap(row => mediaFromRow(row, MEDIA_SOURCE.NEARBY));
  const referenced = Array.isArray(replyContext?.media) && replyContext.media.length &&
    !['unavailable', 'recalled', 'not_requested'].includes(String(replyContext.state || '').toLowerCase())
    ? [{ event_id: replyContext.message_id, occurred_at: replyContext.occurred_at, text: replyContext.text,
        sender_id: replyContext.sender_id, media: replyContext.media }]
    : [];
  const quotedMedia = referenced.flatMap(row => mediaFromRow(row, MEDIA_SOURCE.QUOTE));

  // The old default call treated `recalled` as explicit. Preserve that
  // contract. The automatic Host call opts into fail-closed handling: only a
  // row explicitly marked as materializable can cross into the attachment
  // list; unmarked legacy rows become candidate metadata instead.
  const recalledRows = Array.isArray(recalled) ? recalled : [];
  const explicitRecallRows = recalledRows.filter(row => !automaticRecall ||
    sourceIs(row, MEDIA_SOURCE.EXPLICIT_RECALL, 'explicit_recall', 'soyo_recall_images', 'recalled') ||
    row?.explicit_recall === true);
  const suppressedAutomaticRows = automaticRecall
    ? recalledRows.filter(row => !explicitRecallRows.includes(row))
    : [];
  const recalledMedia = explicitRecallRows.flatMap(row => mediaFromRow(row, MEDIA_SOURCE.EXPLICIT_RECALL));
  const suppressedCandidates = suppressedAutomaticRows.map(candidateMetadata).filter(Boolean);
  const media_candidates = [...automaticRows, ...suppressedCandidates];
  const seen = new Set();
  const ordered = [...currentMedia, ...batchMedia, ...quotedMedia, ...recalledMedia, ...nearbyMedia].filter(item => {
    const identity = item.ref || item.media_index;
    const key = JSON.stringify([item.message_event_id, item.kind, item.media_index, identity]);
    if (seen.has(key)) return false;
    seen.add(key); return true;
  });
  const media = [];
  let pictures = 0, dropped = 0;
  for (const item of ordered) {
    if (media.length >= MAX_MEDIA_SOURCES || picture(item) && pictures >= limit) {
      if (picture(item)) dropped++;
      continue;
    }
    media.push(item);
    if (picture(item)) pictures++;
  }
  return { media, dropped, imageLimit: limit, media_candidates };
}

/**
 * Render the attachment map shown to the model. Indexes are 1-based and must
 * match the attachment order, so the model can connect "#2" to a message.
 */
export function describeMediaSources(list) {
  return (Array.isArray(list) ? list : []).map(row => {
    const timestamp = stamp(row.occurred_at);
    const when = timestamp ? new Date(timestamp * 1000).toLocaleString('sv-SE') : '未知时间';
    const source = row.source || ({ current: MEDIA_SOURCE.CURRENT, batch: MEDIA_SOURCE.BATCH,
      quoted: MEDIA_SOURCE.QUOTE, recalled: MEDIA_SOURCE.EXPLICIT_RECALL, recent: MEDIA_SOURCE.NEARBY }[row.from] || '');
    const who = sourceLabel(source);
    const event = String(row.message_event_id ?? row.event_id ?? row.message_id ?? '').trim() || '未知';
    const text = String(row.message_text || '').replace(/\s+/g, ' ').trim().slice(0, 40);
    return '  #' + row.index + ' ← ' + who + ' event_id=' + event + ' 时间=' + when + (text ? '「' + text + '」' : '');
  }).join('\n');
}

/** The complete note appended to the turn input, or '' when nothing attached. */
export function mediaNoteFor({ attached = [], dropped = 0 }) {
  if (!attached.length) return '';
  return '\n【宿主已把以下原图按顺序作为图片附件附在这条输入后面】\n' + describeMediaSources(attached) +
    '\n占位文字“未解析”只表示没有文字描述，不代表看不到图片。' +
    (dropped > 0 ? '（另有 ' + dropped + ' 张因数量上限未附上）' : '') +
    '\n如果对方说的是“最后那张”“刚才那个图”，按上面标出的来源时间对应，不要拿更早的图当作当前话题。】';
}
