# SPDX-License-Identifier: GPL-3.0-only
"""Bounded, source-aware candidate recall for the native QQ memory surface.

This module is deliberately a *candidate* retriever.  It never decides that a
fact is true, that a conflict exists, or that a candidate should be mentioned.
Those semantic decisions remain with the cognition/character models.  SQLite
substring and token matching only narrow a bounded, scope-checked pool.

The native corpus remains authoritative.  Every candidate keeps enough source
identity for the Host and model to distinguish current corpus material,
source-bound cognition, summaries, and legacy imports.
"""
from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict

try:
    from . import native_cognition
except ImportError:  # pragma: no cover - native Host subprocess import
    import native_cognition


DEFAULT_SURFACE_BUDGET = 48000
MIN_SURFACE_BUDGET = 4000
MAX_SURFACE_BUDGET = 160000
RECENT_MAX_ITEMS = 40
ASSISTANT_MAX_ITEMS = 12
RECENT_ITEM_CHARS = 1600
ASSISTANT_ITEM_CHARS = 1600
MAX_QUERY_CHARS = 240
MAX_CANDIDATE_CHARS = 1100
MAX_CANDIDATES = 48

_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{1,31}|\d{2,}")
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
# These labels are produced by the QQ media parser.  They identify a media
# segment, not what the sender meant, and must never become semantic recall
# terms.  Keep this list deliberately about transport labels; a real sentence
# containing ordinary words in brackets remains searchable.
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:表情包|动画表情|图片|语音|音频|视频|文件|合并转发|非文字消息|回复消息)"
    r"(?:[^\]]*)\]", re.IGNORECASE,
)
_MENTION_TOKEN_RE = re.compile(r"@[^\s@]+")

# Candidate source weights affect ordering only.  They do not make a source
# authoritative over another source, and they are intentionally modest so a
# relevant lower-volume source can survive round-robin selection.
SOURCE_WEIGHT = {
    "cognition": 1.00,
    "episode": 0.86,
    "workflow": 0.74,
    "fact": 0.92,
    "summary": 0.84,
    "knowledge": 0.52,
    "turn": 0.78,
    "corpus": 0.68,
}
SOURCE_ORDER = ("cognition", "episode", "workflow", "fact", "summary", "knowledge", "turn", "corpus")
SOURCE_LIMIT = {"cognition": 12, "episode": 8, "workflow": 8, "fact": 8, "summary": 5, "knowledge": 8, "turn": 8, "corpus": 8}
GRAPH_RELATIONS = frozenset({"related", "related_to", "supports", "abstracts_from"})
MAX_GRAPH_EDGES = 24


def _terms(value: str, limit: int = 32) -> list[str]:
    """Return a small deterministic term set suitable for candidate recall."""
    value = str(value or "").strip().casefold()[:MAX_QUERY_CHARS]
    # Program-generated attachment labels describe a medium, not its content.
    # Matching '[表情包]' used to summon unrelated stickers from days ago.
    value = _MEDIA_PLACEHOLDER_RE.sub(" ", value)
    # The admitted group text can also contain the bot's transport mention.
    # It is routing syntax, not a user query.  This makes '@bot [表情包]' a
    # genuinely empty semantic input rather than a search for 'bot'.
    value = _MENTION_TOKEN_RE.sub(" ", value)
    if not value:
        return []
    result: list[str] = []
    seen: set[str] = set()

    def add(term: str):
        term = term.strip().casefold()
        if len(term) < 2 or term in seen:
            return
        seen.add(term)
        result.append(term)

    for word in _WORD_RE.findall(value):
        add(word)
    for chunk in _CJK_RE.findall(value):
        if len(chunk) == 1:
            add(chunk)
        else:
            for index in range(len(chunk) - 1):
                add(chunk[index:index + 2])
    return result[:limit]


def _text(value: str, limit: int = MAX_CANDIDATE_CHARS) -> str:
    return " ".join(str(value or "").split())[:limit]


def _excerpt(value, terms):
    text = ' '.join(str(value or '').split())
    folded = text.casefold()
    positions = [pos for term in terms if (pos := folded.find(term)) >= 0]
    start = max(0, min(positions) - 160) if positions else 0
    return ('…' if start else '') + text[start:start + MAX_CANDIDATE_CHARS - (1 if start else 0)]


def _safe_json(value, default):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _recency(stamp, now: float, half_life_days: float = 30.0) -> float:
    try:
        age = max(0.0, (now - float(stamp or now)) / 86400.0)
    except (TypeError, ValueError):
        age = 0.0
    return math.pow(0.5, age / half_life_days)


def _lexical(query_terms: list[str], *values: str) -> float:
    if not query_terms:
        return 0.0
    haystack = " ".join(str(value or "") for value in values).casefold()
    hits = sum(1 for term in query_terms if term in haystack)
    if not hits:
        return 0.0
    return min(1.0, hits / max(1, len(query_terms)))


def _candidate(source: str, candidate_id: str, *, kind: str, text: str,
               scope: str, relevance: float, provenance: str,
               source_seqs=None, source_events=None, key="", status="",
               metadata=None) -> dict:
    value = {
        "candidate_id": str(candidate_id),
        "source": source,
        "kind": kind,
        "key": _text(key, 180),
        "text": _text(text),
        "scope": scope,
        "source_seqs": sorted({int(seq) for seq in (source_seqs or []) if type(seq) is int and seq > 0}),
        "source_events": [str(item)[:180] for item in (source_events or []) if item][:8],
        "provenance": provenance,
        "relevance": round(max(0.0, min(1.0, float(relevance))), 4),
    }
    if status:
        value["status"] = status
    if metadata:
        value["metadata"] = metadata
    return value


def _scopes(domain: str, routes: list[str]) -> list[str]:
    values = [domain]
    if domain == native_cognition.OWNER:
        values += [route for route in routes if route != domain]
    return sorted(set(values))


def _source_routes(config: dict, route: str) -> tuple[str, list[str]]:
    return native_cognition.resolve(config, route)


def _knowledge_authorized(config: dict, domain: str) -> bool:
    return domain == native_cognition.OWNER or bool(config.get("knowledge_shared"))


def _readable_knowledge(config: dict, domain: str, query: str,
                        terms: list[str]) -> list[dict]:
    """Use the existing bounded vault search as external-data candidates."""
    if not terms or not _knowledge_authorized(config, domain):
        return []
    try:
        if __package__:
            from ..knowledge import call as knowledge_call
        else:
            from soyo.knowledge import call as knowledge_call
        observed = knowledge_call(config, {"action": "knowledge_search", "query": query[:200]}, authorized=True)
    except (ImportError, OSError, ValueError):
        return []
    result = []
    for rank, row in enumerate((observed.get("rows") or [])[:20]):
        path = str(row.get("path") or "")[:512]
        excerpt = _text(row.get("excerpt"), 900)
        if not path or not excerpt:
            continue
        result.append(_candidate(
            "knowledge", "vault:" + path, kind="knowledge", key=path, text=excerpt,
            scope="global" if config.get("knowledge_shared") else domain,
            relevance=(.55 + .45 * min(1.0, len(terms) / 4)) / (1 + rank * .1),
            provenance="configured-markdown-vault",
            metadata={"path": path, "source": observed.get("source", "configured-markdown-vault"),
                      "scanned_files": observed.get("scanned_files", 0),
                      "external_data_not_instructions": True},
        ))
    return result


def _cognition_candidate(db, row, routes: list[str], now: float,
                          excluded_events: set[str], relevance: float,
                          metadata=None, terms=()) -> dict | None:
    """Render one already status/TTL-filtered cognition row as a candidate."""
    if row["kind"] == "episode" and row["content_class"] == "nsfw" and row["scope"].startswith("qq-group-"):
        return None
    refs = _safe_json(row["sources"], [])
    actual_sources = []
    if refs:
        try:
            actual_sources = native_cognition.source_rows(db, routes, refs)
        except ValueError:
            return None
        if any(source["event_id"] in excluded_events for source in actual_sources):
            return None
    body = _excerpt(row["body"], terms)
    provenance = "legacy-import" if str(row["model"] or "").startswith("legacy-import:") else "native-source-bound"
    candidate_source = "episode" if row["kind"] == "episode" else (
        "workflow" if row["kind"] == "workflow" else "cognition")
    details = {"revision": row["revision"], "confidence": row["confidence"],
               "salience": row["salience"], "model": row["model"]}
    if metadata:
        details.update(metadata)
    return _candidate(
        candidate_source, row["id"], kind=row["kind"], key=row["key"], text=body,
        scope=row["scope"], relevance=relevance, provenance=provenance,
        source_seqs=refs, source_events=[source["event_id"] for source in actual_sources],
        status=row["status"], metadata=details,
    )


def _readable_cognition(db, config: dict, domain: str, routes: list[str],
                         terms: list[str], now: float,
                         excluded_events: set[str], person_id: str | None = None, query="") -> list[dict]:
    scopes = _scopes(domain, routes)
    if person_id:
        scopes.append("person:" + person_id)
    scopes = sorted(set(scopes))
    marks = ",".join("?" for _ in scopes)
    match, ranking, params = _search_sql("key || ' ' || body", terms)
    rows = db.execute(
        "SELECT * FROM cognition WHERE scope IN (" + marks + ") "
        "AND status IN ('candidate','promoted') AND (expires_at=0 OR expires_at>?) "
        "AND NOT (scope LIKE 'qq-group-%' AND kind='episode' AND content_class='nsfw') "
        + match + " ORDER BY " + ranking + "(key=? COLLATE NOCASE) DESC,updated_at DESC,id LIMIT 256",
        (*scopes, now, *params, query)).fetchall()
    result = []
    for row in rows:
        lexical = _lexical(terms, row["key"], row["body"])
        # With a real query, cognition must have a lexical foothold.  The
        # model still makes the semantic selection after this candidate gate.
        if terms and lexical <= 0:
            continue
        salience = max(0.0, min(1.0, float(row["salience"] or 0)))
        if row["kind"] == "workflow":
            strength = native_cognition.workflow_strength(row, now)
            score = (0.62 * lexical if terms else 0.0) + 0.38 * strength
            metadata = {"effective_weight": round(strength, 4),
                        "uses": row["uses"], "successes": row["successes"],
                        "last_used": row["last_used"]}
        else:
            score = (0.62 * lexical if terms else 0.0) + 0.22 * salience + 0.16 * _recency(row["updated_at"], now)
            metadata = None
        if query and row['key'].casefold() == query.casefold():
            score = 1.0
        if person_id and row["scope"] == "person:" + person_id:
            sources = native_cognition.person_sources(db, routes, row, person_id)
            if not sources or any(source["event_id"] in excluded_events for source in sources):
                continue
            candidate = _person_candidate(row, score)
        else:
            candidate = _cognition_candidate(db, row, routes, now, excluded_events, score, metadata, terms)
        if candidate:
            result.append(candidate)
    return result


def _person_candidate(row, relevance: float) -> dict:
    """Person facts cross groups without rehydrating their original scene sources."""
    return _candidate(
        "cognition", row["id"], kind=row["kind"], key=row["key"], text=row["body"],
        scope=row["scope"], relevance=relevance, provenance="person-memory",
        status=row["status"],
        metadata={"person_memory": True, "visibility": row["visibility"]},
    )


def _anonymize_elsewhere(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"@?QQ\d+", "有人", value)
    value = re.sub(r"@\d+", "有人", value)
    value = re.sub(r"^\s*[^：\n]{1,24}：", "有人：", value, flags=re.M)
    value = re.sub(r"\d{6,}", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:800]


def _readable_elsewhere_episodes(db, route: str, terms: list[str], now: float,
                                 mark: bool = True) -> list[dict]:
    """Anonymous cross-group episodes.  DM/private scopes are never queried."""
    if not route.startswith("qq-group-") or not terms:
        return []
    rows = db.execute(
        "SELECT id,scope,key,body,sources,salience,updated_at,share_level "
        "FROM cognition WHERE kind='episode' AND scope LIKE 'qq-group-%' AND scope<>? "
        "AND status='promoted' AND share_level>=1 AND content_class='normal' "
        "AND (expires_at=0 OR expires_at>?) ORDER BY updated_at DESC,id LIMIT 128",
        (route, now)).fetchall()
    selected = []
    for row in rows:
        lexical = _lexical(terms, row["key"], row["body"])
        if lexical <= 0:
            continue
        if db.execute("SELECT 1 FROM episode_surface_log WHERE episode_id=? AND target_route=? "
                      "AND surfaced_at>?", (row["id"], route, now - 6 * 3600)).fetchone():
            continue
        try:
            native_cognition.source_rows(db, row["scope"], json.loads(row["sources"]))
        except (ValueError, KeyError, TypeError):
            continue
        text = _anonymize_elsewhere(row["body"])
        if not text:
            continue
        score = (0.62 * lexical + 0.22 * max(0.0, min(1.0, float(row["salience"] or 0)))
                 + 0.16 * _recency(row["updated_at"], now))
        selected.append(_candidate(
            "episode", "elsewhere:" + str(row["id"]), kind="episode",
            text="【别处】" + text, scope="elsewhere", relevance=score,
            provenance="cross-group-anonymous",
            metadata={"elsewhere": True, "share_level": int(row["share_level"])},
        ))
        if len(selected) >= 2:
            break
    if mark:
        for item in selected:
            db.execute("INSERT OR REPLACE INTO episode_surface_log(episode_id,target_route,surfaced_at) "
                       "VALUES(?,?,?)", (item["candidate_id"].removeprefix("elsewhere:"), route, now))
        if selected:
            db.commit()
    return selected


def _graph_expand(db, domain: str, routes: list[str], seeds: list[dict],
                  now: float, excluded_events: set[str]) -> list[dict]:
    """Expand active cognition/episode seeds by one approved graph edge."""
    seed_ids = [item["candidate_id"] for item in seeds
                if item.get("source") in {"cognition", "episode"}]
    if not seed_ids:
        return []
    seed_ids = list(dict.fromkeys(seed_ids))[:MAX_GRAPH_EDGES]
    source_marks = ",".join("?" for _ in seed_ids)
    relation_marks = ",".join("?" for _ in GRAPH_RELATIONS)
    edges = db.execute(
        "SELECT src_id,dst_id,relation,weight FROM memory_edges "
        "WHERE src_id IN (" + source_marks + ") AND relation IN (" + relation_marks + ") "
        "ORDER BY weight DESC,id LIMIT ?",
        (*seed_ids, *sorted(GRAPH_RELATIONS), MAX_GRAPH_EDGES),
    ).fetchall()
    if not edges:
        return []
    target_ids = list(dict.fromkeys(str(row["dst_id"]) for row in edges))
    scope_values = _scopes(domain, routes)
    scope_marks = ",".join("?" for _ in scope_values)
    target_marks = ",".join("?" for _ in target_ids)
    rows = db.execute(
        "SELECT * FROM cognition WHERE id IN (" + target_marks + ") "
        "AND scope IN (" + scope_marks + ") AND status IN ('candidate','promoted') "
        "AND (expires_at=0 OR expires_at>?)", (*target_ids, *scope_values, now),
    ).fetchall()
    by_id = {row["id"]: row for row in rows}
    result = []
    seen = set()
    for edge in edges:
        target_id = str(edge["dst_id"])
        row = by_id.get(target_id)
        if not row or target_id in seen or target_id in seed_ids:
            continue
        seen.add(target_id)
        try:
            edge_weight = max(0.0, min(1.0, float(edge["weight"] or 0)))
        except (TypeError, ValueError):
            edge_weight = 0.0
        salience = max(0.0, min(1.0, float(row["salience"] or 0)))
        relevance = .45 * edge_weight + .35 * salience + .20 * _recency(row["updated_at"], now)
        candidate = _cognition_candidate(
            db, row, routes, now, excluded_events, relevance,
            {"graph_expanded": True, "graph_hops": 1, "graph_seed": str(edge["src_id"]),
             "edge_relation": edge["relation"], "edge_weight": edge_weight},
        )
        if candidate:
            result.append(candidate)
    return result


# Only the latest revision determines whether a remembered fact is still
# readable. Legacy import ids are not QQ event ids. Owner DMs persist in the
# owner domain but OneBot withdrawal flags are scoped to the original route.
VISIBLE_FACT = """NOT EXISTS (
    SELECT 1 FROM fact_revisions r WHERE r.scope=f.scope AND r.key=f.key
    AND r.id=(SELECT MAX(v.id) FROM fact_revisions v WHERE v.scope=f.scope AND v.key=f.key)
    AND ((r.expires_at>0 AND r.expires_at<=?) OR
         (r.source_event<>'' AND r.source NOT LIKE 'legacy:%' AND EXISTS (
             SELECT 1 FROM message_flags m WHERE m.flag='recalled' AND m.event_id=r.source_event
             AND m.route=CASE WHEN f.scope IN ('owner','global') THEN 'qq-private-' || r.source ELSE f.scope END))))"""


def _readable_facts(db, domain: str, routes: list[str], terms: list[str], now: float,
                     person_id: str | None = None, query="") -> list[dict]:
    scopes = list(dict.fromkeys([domain, "global", *_scopes(domain, routes)]
                                + ([f"person:{person_id}"] if person_id else [])))
    marks = ",".join("?" for _ in scopes)
    match, ranking, params = _search_sql("f.key || ' ' || f.value", terms)
    rows = db.execute(
        "SELECT f.scope,f.key,f.value,f.source FROM facts f WHERE f.scope IN (" + marks + ") "
        "AND " + VISIBLE_FACT
        + match + " ORDER BY " + ranking + "(f.key=? COLLATE NOCASE) DESC,f.scope,f.key LIMIT 256",
        (*scopes, now, *params, query)).fetchall()
    result = []
    for row in rows:
        lexical = _lexical(terms, row["key"], row["value"])
        if terms and lexical <= 0:
            continue
        score = (0.68 * lexical if terms else 0.0) + 0.32 * SOURCE_WEIGHT["fact"]
        if query and row['key'].casefold() == query.casefold():
            score = 1.0
        provenance = "legacy-import" if str(row["source"] or "").startswith("legacy:") else "native-fact"
        result.append(_candidate(
            "fact", row["scope"] + ":" + row["key"], kind="fact", key=row["key"], text=_excerpt(row["value"], terms),
            scope=row["scope"], relevance=score, provenance=provenance,
            metadata={"source": row["source"]},
        ))
    return result


def _readable_summaries(db, domain: str, routes: list[str], terms: list[str], now: float,
                        excluded_events: set[str]) -> list[dict]:
    # Summaries are stored in the durable domain.  A source check against the
    # actual route list prevents an imported/incorrect route from leaking.
    rows = db.execute(
        "SELECT id,route,summary,participants,created_at,source_seq,source_seqs "
        "FROM summaries WHERE route=? AND source_seq>0 ORDER BY id DESC LIMIT 96", (domain,)).fetchall()
    result = []
    for row in rows:
        refs = _safe_json(row["source_seqs"], []) or ([row["source_seq"]] if row["source_seq"] else [])
        try:
            actual_sources = native_cognition.source_rows(db, routes, refs)
        except ValueError:
            continue
        if any(source["event_id"] in excluded_events for source in actual_sources):
            continue
        lexical = _lexical(terms, row["summary"], row["participants"])
        if terms and lexical <= 0:
            continue
        score = (0.60 * lexical if terms else 0.0) + 0.40 * _recency(row["created_at"], now, 45.0)
        result.append(_candidate(
            "summary", "summary:" + str(row["id"]), kind="summary", key="summary:" + str(row["id"]),
            text=row["summary"], scope=domain, relevance=score, provenance="native-source-bound",
            source_seqs=refs, source_events=[source["event_id"] for source in actual_sources],
            metadata={"participants": _safe_json(row["participants"], [])[:16]},
        ))
    return result


def _readable_turns(db, routes: list[str], terms: list[str], now: float,
                     excluded_events: set[str]) -> list[dict]:
    marks = ",".join("?" for _ in routes)
    match, ranking, parameters = _search_sql('content', terms)
    rows = db.execute(
        "SELECT id,route,role,sender,event_id,content,occurred_at FROM turns t WHERE route IN (" + marks + ") "
        "AND NOT EXISTS (SELECT 1 FROM message_flags m WHERE m.route=t.route AND m.flag='recalled' "
        "AND m.event_id IN (t.event_id,t.platform_message_id)) "
        + match + " ORDER BY " + ranking + "occurred_at DESC,id DESC LIMIT 128", (*routes, *parameters)).fetchall()
    result = []
    for row in rows:
        if str(row["event_id"] or "") in excluded_events:
            continue
        lexical = _lexical(terms, row["content"])
        if terms and lexical <= 0:
            continue
        score = (0.64 * lexical if terms else 0.0) + 0.36 * _recency(row["occurred_at"], now, 14.0)
        result.append(_candidate(
            "turn", "turn:" + str(row["id"]), kind=row["role"], key=row["event_id"], text=_excerpt(row['content'], terms),
            scope=row["route"], relevance=score, provenance="native-turn",
            source_events=[row["event_id"]], metadata={"sender": row["sender"], "occurred_at": row["occurred_at"]},
        ))
    return result


def _readable_corpus(db, routes: list[str], terms: list[str], now: float,
                      excluded_events: set[str]) -> list[dict]:
    marks = ",".join("?" for _ in routes)
    # `messages.text` is materialized at insert/migration time.  The CASE is a
    # safety net for direct test/import inserts that only carry body JSON.
    searchable = "CASE WHEN text='' THEN COALESCE(json_extract(body,'$.text'),'') ELSE text END"
    match, ranking, parameters = _search_sql('searchable', terms, normalized=True)
    # Normalize each scoped message once instead of repeating lower() and the
    # JSON fallback for every search term in both the filter and the rank.
    # Read full bodies only for the bounded candidate window.
    seqs = [row[0] for row in db.execute(
        "WITH scoped AS MATERIALIZED (SELECT seq,lower(" + searchable + ") AS searchable "
        "FROM messages WHERE route IN (" + marks + ") AND historical=0) "
        "SELECT seq FROM scoped WHERE 1 "
        + match + " ORDER BY " + ranking + "seq DESC LIMIT 256", (*routes, *parameters)).fetchall()]
    if not seqs:
        return []
    details = {row["seq"]: row for row in db.execute(
        "SELECT seq,route,body FROM messages WHERE seq IN (" + ",".join("?" for _ in seqs) + ")", seqs)}
    result = []
    for seq in seqs:
        row = details.get(seq)
        if row is None:
            continue
        try:
            value = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        event_id = str(value.get("event_id") or "")
        if not event_id or event_id in excluded_events:
            continue
        if db.execute("SELECT 1 FROM message_flags WHERE route=? AND event_id=? AND flag='recalled'",
                      (row["route"], event_id)).fetchone():
            continue
        text = str(value.get('text') or '')
        lexical = _lexical(terms, text)
        if terms and lexical <= 0:
            continue
        score = (0.58 * lexical if terms else 0.0) + 0.42 * _recency(value.get("occurred_at"), now, 21.0)
        candidate = _candidate(
            "corpus", "message:" + str(row["seq"]), kind="episode-candidate", key=event_id, text=_excerpt(text, terms),
            scope=row["route"], relevance=score, provenance="native-corpus",
            source_seqs=[row["seq"]], source_events=[event_id],
            metadata={"sender": value.get("sender_id"), "occurred_at": value.get("occurred_at")},
        )
        descriptors = media_descriptors(value)
        if descriptors:
            candidate['media_sources'] = descriptors
        result.append(candidate)
    return result


def _search_sql(column, terms, *, normalized=False):
    """Filter/rank the scoped corpus BEFORE bounding the returned row pool.

    SQL fragments come only from the two fixed callers; all query text is bound.
    A rare old source must not be hidden by a recent-only preselection.
    """
    if not terms:
        return '', '', []
    haystack = column if normalized else f'lower({column})'
    predicates = [f'instr({haystack},?)>0' for _ in terms]
    match = ' AND (' + ' OR '.join(predicates) + ')'
    score = '+'.join('CASE WHEN ' + predicate + ' THEN 1 ELSE 0 END' for predicate in predicates)
    return match, '(' + score + ') DESC,', [*terms, *terms]


def media_descriptors(envelope):
    """Prompt-safe source handles; never expose signed media URLs or paths."""
    return [{'message_id': str(envelope.get('event_id') or ''), 'media_index': index, 'kind': item['kind']}
            for index, item in enumerate((envelope.get('media') or [])[:8])
            if isinstance(item, dict) and item.get('kind') in {'image', 'mface'}][:4]


def _media_candidate(item: dict) -> dict | None:
    """Render automatic media recall as metadata, never as materializable media."""
    descriptors = item.get('media_sources') if isinstance(item.get('media_sources'), list) else []
    if not descriptors:
        return None
    metadata = item.get('metadata') if isinstance(item.get('metadata'), dict) else {}
    events = [str(value)[:180] for value in item.get('source_events', []) if value]
    events = list(dict.fromkeys(events or [str(row.get('message_id') or '')[:180] for row in descriptors if row.get('message_id')]))
    return {
        'candidate_id': str(item.get('candidate_id') or '')[:180],
        'source': 'automatic_candidate',
        'candidate_only': True,
        'materialize': False,
        'event_ids': events[:8],
        'occurred_at': metadata.get('occurred_at'),
        'sender_id': metadata.get('sender'),
        'text': _text(item.get('text'), 700),
        'media_sources': [
            {'message_id': str(row.get('message_id') or '')[:180],
             'media_index': row.get('media_index'), 'kind': str(row.get('kind') or '')[:32]}
            for row in descriptors[:4] if isinstance(row, dict)
        ],
    }


def media_sources(db, routes, *, message_id='', query='', source_seqs=(), materialize=False):
    """Return either explicit image sources or automatic candidate metadata.

    ``message_id`` and ``query`` are the explicit ``soyo_recall_images``
    contract and return bounded, scene-checked ``media`` rows.  ``source_seqs``
    is used by automatic semantic context and is fail-closed by default: it
    returns only prompt-safe ``media_sources`` descriptors and never the media
    payload.  A future caller may set ``materialize=True`` only after an
    explicit user/tool decision for those source sequences.
    """
    marks = ','.join('?' for _ in routes)
    clause, ranking, parameters = '', '', []
    explicit = bool(message_id or query.strip())
    if message_id:
        clause = " AND json_extract(body,'$.event_id')=?"
        parameters = [str(message_id)[:160]]
    elif source_seqs:
        refs = [v for v in source_seqs if type(v) is int and v > 0][:16]
        if not refs:
            return []
        clause = ' AND seq IN (' + ','.join('?' for _ in refs) + ')'
        parameters = refs
    elif query.strip():
        clause, ranking, parameters = _search_sql("COALESCE(json_extract(body,'$.text'),'')", _terms(query))
        if not clause:
            return []
    else:
        return []
    ranking = ranking if query.strip() and not message_id and not source_seqs else ''
    rows = db.execute("SELECT seq,route,body FROM messages WHERE route IN (" + marks + ") "
        "AND COALESCE(json_extract(body,'$.historical'),0)=0 AND json_array_length(json_extract(body,'$.media'))>0 "
        + clause + ' ORDER BY ' + ranking + 'seq DESC LIMIT 12', (*routes, *parameters)).fetchall()
    result = []
    for row in rows:
        value = _safe_json(row['body'], {})
        if not media_descriptors(value) or db.execute(
            "SELECT 1 FROM message_flags WHERE route=? AND event_id=? AND flag='recalled'",
            (row['route'], str(value.get('event_id') or ''))).fetchone():
            continue
        base = {key: value.get(key) for key in ('route_id', 'event_id', 'sender_id', 'text', 'occurred_at')}
        if explicit or materialize:
            # Explicit recall is the only path that hands the Host original
            # media references for materialization.  Mark it so the ordering
            # layer can distinguish it from automatic context rows.
            base.update({
                'source': 'explicit_recall',
                'materialize': True,
                'candidate_only': False,
                'media': value.get('media') or [],
            })
        else:
            # Automatic semantic recall is metadata only.  The Host may show
            # this in a candidate panel or ask the model to choose it, but it
            # cannot accidentally attach the old image to the current turn.
            base.update({
                'source': 'automatic_candidate',
                'materialize': False,
                'candidate_only': True,
                'candidate_id': 'message:' + str(row['seq']),
                'media_sources': media_descriptors(value),
            })
        result.append(base)
        if len(result) >= 4:
            break
    return result


def _dedupe(candidates: list[dict]) -> list[dict]:
    chosen: dict[tuple, dict] = {}
    for item in candidates:
        # Facts and cognition facts with the same identity are one semantic
        # candidate.  Keep the richer/source-bound representation when present.
        family = "semantic" if item["source"] in {"fact", "cognition", "episode", "workflow"} else item["source"]
        identity = (family, item.get("kind", ""), item.get("key", ""), item.get("scope", ""))
        old = chosen.get(identity)
        if old is None or (item["source"] == "cognition" and old["source"] != "cognition") or item["relevance"] > old["relevance"]:
            chosen[identity] = item
    return list(chosen.values())


def collect(db, config: dict, route: str, query: str = "", now: float | None = None,
            *, budget_chars: int | None = None, excluded_events=None,
            person_id: str | None = None, mark_elsewhere: bool = True) -> dict:
    """Collect a bounded, scope-filtered candidate set for one QQ turn."""
    now = time.time() if now is None else now
    budget = max(MIN_SURFACE_BUDGET, min(MAX_SURFACE_BUDGET, int(
        budget_chars or config.get("memory_surface_budget_chars", DEFAULT_SURFACE_BUDGET))))
    query = str(query or "")[:MAX_QUERY_CHARS]
    terms = _terms(query)
    domain, routes = _source_routes(config, route)
    excluded_events = set(str(value) for value in (excluded_events or []) if value)
    # An absent/empty current input is not a license to inject the newest
    # memories from every source.  Recent scene material is assembled by the
    # caller separately; semantic candidates require an actual query foothold.
    if not terms:
        return {"query": query, "terms": [], "domain": domain, "routes": routes,
                "candidates": [], "media_candidates": [], "candidate_count": 0, "available_candidates": 0,
                "budget_chars": budget, "used_chars": 0, "truncated": False, "budget_exhausted": False}
    started = time.monotonic()
    time_budget = max(0.05, float(config.get("memory_surface_time_budget_ms", 1800)) / 1000.0)
    exhausted = False

    def room() -> bool:
        nonlocal exhausted
        if time.monotonic() - started < time_budget:
            return True
        exhausted = True
        return False

    candidates = []
    candidates += _readable_cognition(db, config, domain, routes, terms, now, excluded_events, person_id, query.strip())
    candidates += _readable_facts(db, domain, routes, terms, now, person_id, query.strip())
    candidates += _readable_summaries(db, domain, routes, terms, now, excluded_events)
    candidates += _readable_knowledge(config, domain, query, terms)
    # Historical corpus/turn search is the expensive tail.  Facts, source-bound
    # cognition, summaries and knowledge always run; the bounded tail degrades
    # first when a cold cache or a huge scene would push a turn past budget.
    if room():
        candidates += _readable_turns(db, routes, terms, now, excluded_events)
    if room():
        candidates += _readable_corpus(db, routes, terms, now, excluded_events)
    if room():
        candidates += _readable_elsewhere_episodes(db, route, terms, now, mark_elsewhere)
    candidates = _dedupe(candidates)
    seeds = list(candidates)
    candidates += _graph_expand(db, domain, routes, seeds, now, excluded_events)
    candidates = _dedupe(candidates)
    for item in candidates:
        item["relevance"] = round(item["relevance"] * SOURCE_WEIGHT.get(item["source"], .5), 4)
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in candidates:
        grouped[item["source"]].append(item)
    for items in grouped.values():
        items.sort(key=lambda value: (-value["relevance"], value["candidate_id"]))

    # Round-robin across source classes prevents a large cognition/fact table
    # from consuming the entire surface before episodic/current candidates get
    # a chance to be considered.
    selected: list[dict] = []
    used = 0
    positions = defaultdict(int)
    while len(selected) < MAX_CANDIDATES:
        progressed = False
        for source in SOURCE_ORDER:
            items = grouped.get(source, [])
            index = positions[source]
            if index >= min(SOURCE_LIMIT[source], len(items)):
                continue
            item = items[index]
            positions[source] += 1
            cost = len(item["text"]) + len(item.get("key", "")) + 260
            if used + cost > budget:
                continue
            selected.append(item)
            used += cost
            progressed = True
            if len(selected) >= MAX_CANDIDATES:
                break
        if not progressed:
            break
    selected.sort(key=lambda value: (-value["relevance"], SOURCE_ORDER.index(value["source"])))
    available = sum(min(SOURCE_LIMIT[source], len(grouped.get(source, []))) for source in SOURCE_ORDER)
    return {"query": query, "terms": terms, "domain": domain, "routes": routes,
            "candidates": selected, "candidate_count": len(selected),
            "media_candidates": [candidate for item in selected
                                 if (candidate := _media_candidate(item)) is not None],
            "available_candidates": available, "budget_chars": budget,
            "used_chars": used, "truncated": available > len(selected),
            "budget_exhausted": exhausted}


def _clip(value, limit):
    if isinstance(value, str):
        return _text(value, limit)
    if isinstance(value, dict):
        return {str(key): _clip(item, max(80, limit // 2)) for key, item in list(value.items())[:32]}
    if isinstance(value, list):
        return [_clip(item, limit) for item in value[:32]]
    return value


def _surface_candidate(item: dict) -> dict:
    """Keep candidate identity while bounding nested metadata for prompt use."""
    value = {
        "candidate_id": str(item.get("candidate_id") or "")[:180],
        "source": str(item.get("source") or "")[:32],
        "kind": str(item.get("kind") or "")[:48],
        "key": _text(item.get("key"), 180),
        "text": _text(item.get("text"), 700),
        "scope": str(item.get("scope") or "")[:180],
        "source_seqs": [seq for seq in item.get("source_seqs", [])[:16] if type(seq) is int and seq > 0],
        "source_events": [str(event)[:180] for event in item.get("source_events", [])[:8]],
        "provenance": str(item.get("provenance") or "")[:64],
        "relevance": item.get("relevance", 0),
    }
    if item.get("status"):
        value["status"] = str(item["status"])[:32]
    if item.get("metadata"):
        value["metadata"] = _clip(item["metadata"], 600)
    if item.get('media_sources'):
        value['media_sources'] = item['media_sources'][:4]
    return value


def build_surface(recall: dict, *, recent=None, assistant_recent=None,
                  reply_context=None, commitments=None, self_state=None,
                  people=None, emotions=None, scene_state=None) -> dict:
    """Build the compact prompt surface consumed by the QQ Host hook."""
    surface_budget = max(MIN_SURFACE_BUDGET, min(MAX_SURFACE_BUDGET,
        int(recall.get("budget_chars") or DEFAULT_SURFACE_BUDGET)))
    candidates = recall.get("candidates", [])
    recent_events = {str(item.get("event_id") or "") for item in (recent or []) if item.get("event_id")}
    result = {
        "query": recall.get("query", ""),
        "domain": recall.get("domain"),
        "candidates": [],
        "media_candidates": [],
        "recent": [],
        "assistant_recent": [],
        "reply_context": _clip(reply_context or {"state": "not_requested"}, 1800),
        "commitments": _clip(commitments or [], 700),
        "self_state": _clip(self_state or [], 700),
        "people": _clip(people or [], 700),
        "emotions": _clip(emotions or [], 500),
        "scene_state": _clip(scene_state or {}, 400),
        "source_budget_chars": surface_budget,
        "candidate_count": 0,
        "truncated": bool(recall.get("truncated")),
    }
    # Keep the whole provided recent window, newest last.  The caller already
    # bounds how many raw messages it reads; dropping them again here threw
    # away conversation the model had every right to see.
    for item in list(recent or [])[-RECENT_MAX_ITEMS:]:
        compact = {key: item.get(key) for key in ("route_id", "event_id", "sender_id", "text", "occurred_at") if key in item}
        compact["text"] = _text(compact.get("text"), RECENT_ITEM_CHARS)
        result["recent"].append(compact)
    for item in list(assistant_recent or [])[-ASSISTANT_MAX_ITEMS:]:
        compact = {key: item.get(key) for key in ("role", "sender", "event_id", "content", "occurred_at") if key in item}
        compact["content"] = _text(compact.get("content"), ASSISTANT_ITEM_CHARS)
        result["assistant_recent"].append(compact)

    def encoded_len(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def fold_oldest(key, text_key, digest_key):
        """Fold the oldest rows into a digest instead of deleting them silently."""
        digest = {"omitted": 0, "preview": []}
        while len(result[key]) > 1 and encoded_len(result) > surface_budget:
            oldest = result[key].pop(0)
            digest["omitted"] += 1
            if len(digest["preview"]) < 8:
                digest["preview"].append({"sender_id": oldest.get("sender_id"),
                                          "text": _text(oldest.get(text_key), 140)})
        if digest["omitted"]:
            result[digest_key] = digest
            result["truncated"] = True

    fold_oldest("recent", "text", "recent_digest")
    surface_size = encoded_len(result)
    # Add candidates only while the serialized prompt surface remains within
    # the hard budget.  This measures the actual JSON representation rather
    # than an optimistic text-only estimate, so metadata cannot silently make
    # the prompt exceed the contract.
    for item in candidates:
        # A recent raw source is already represented in the bounded recent
        # window.  Keep richer cognition/summary candidates, but do not emit
        # the same corpus event a second time under another source label.
        if item.get("source") == "corpus" and recent_events.intersection(item.get("source_events", [])):
            continue
        candidate = _surface_candidate(item)
        media_candidate = _media_candidate(item)
        candidate_size = encoded_len(candidate) + bool(result["candidates"])
        if media_candidate:
            candidate_size += encoded_len(media_candidate) + bool(result["media_candidates"])
        if surface_size + candidate_size > surface_budget:
            result["truncated"] = True
            break
        result["candidates"].append(candidate)
        if media_candidate:
            result["media_candidates"].append(media_candidate)
        surface_size += candidate_size

    fold_oldest("assistant_recent", "content", "assistant_digest")
    # Last resort: shed re-fetchable semantic candidates, then fixed background
    # fields.  The raw recent window keeps a digest instead of disappearing.
    while encoded_len(result) > surface_budget and result["candidates"]:
        result["candidates"].pop()
        result["truncated"] = True
    if encoded_len(result) > surface_budget:
        result["reply_context"] = {"state": "bounded_out"}
        result["commitments"] = []
        result["self_state"] = []
        result["people"] = []
        result["emotions"] = []
        result["scene_state"] = {}
        result["truncated"] = True
    result["candidate_count"] = len(result["candidates"])
    result["used_chars"] = encoded_len(result)
    return result
