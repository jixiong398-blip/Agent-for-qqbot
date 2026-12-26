# SPDX-License-Identifier: GPL-3.0-only
"""Source-bound native cognition records; no model calls or Hermes runtime imports.

The executor supplies semantic interpretations.  This module checks real corpus
sources, revision/scope/retraction rules and persists candidates/promotions.  It
does not claim deterministic snippets are semantic summaries.

Two deployment-level concepts are added here without weakening the source rules:

* A **memory domain** is the durable identity of a conversation owner.  The
  trusted owner's QQ private scene and the owner Web session share one domain
  (``owner``); groups and other private scenes remain isolated.
* A **batch watermark** only advances for applied or explicitly discarded
  batches. Failed/stale batches retain their sources even after automatic
  dispatch stops. Exhaustion never counts as successful consolidation.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time

if __package__:
    from . import native_reflection
else:
    import native_reflection


OWNER = "owner"
KINDS = {"fact", "episode", "workflow", "person", "emotion", "self", "knowledge"}
READ_ACTIONS = {"cognition_prepare", "cognition_read", "cognition_status", "cognition_due"}
ACTIONS = READ_ACTIONS | {"cognition_apply", "cognition_dispatched", "cognition_failed",
                          "correct_memory", "forget_memory", "workflow_used"}
SECRET = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|(?:access_token|api_key|app_secret)\s*[:=]", re.I)
QQ_ROUTE = re.compile(r"qq-(group|private)-[1-9][0-9]{0,19}")
WEB_ROUTE = re.compile(r"dsh-owner:([A-Za-z0-9_.:-]{1,160})")
WORKFLOW_HALF_LIFE_DAYS = 1.0
WORKFLOW_MIN_WEIGHT = 0.02
WORKFLOW_MAX_WEIGHT = 1.0
# Includes the initial dispatch. Restarting the Host must not renew this budget.
MAX_ROLL_ATTEMPTS = 3
ROLL_RETRY_SECONDS = 300


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cognition (
            id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
            body TEXT NOT NULL, status TEXT NOT NULL, confidence REAL NOT NULL, salience REAL NOT NULL,
            sources TEXT NOT NULL, revision INTEGER NOT NULL, model TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL DEFAULT 0,
            last_used REAL NOT NULL DEFAULT 0, uses INTEGER NOT NULL DEFAULT 0, successes INTEGER NOT NULL DEFAULT 0,
            share_level INTEGER NOT NULL DEFAULT 0, content_class TEXT NOT NULL DEFAULT 'normal',
            visibility TEXT NOT NULL DEFAULT 'scene',
            UNIQUE(scope,kind,key));
        CREATE INDEX IF NOT EXISTS idx_cognition_scope_status ON cognition(scope,status,updated_at);
        CREATE TABLE IF NOT EXISTS episode_surface_log (
            episode_id TEXT NOT NULL, target_route TEXT NOT NULL, surfaced_at REAL NOT NULL,
            PRIMARY KEY(episode_id,target_route));
        CREATE TABLE IF NOT EXISTS cognition_revisions (
            id INTEGER PRIMARY KEY, memory_id TEXT NOT NULL, revision INTEGER NOT NULL,
            body TEXT NOT NULL, status TEXT NOT NULL, sources TEXT NOT NULL, reason TEXT NOT NULL,
            created_at REAL NOT NULL, UNIQUE(memory_id,revision));
        CREATE TABLE IF NOT EXISTS cognition_batches (
            id TEXT PRIMARY KEY, route TEXT NOT NULL, after_seq INTEGER NOT NULL, through_seq INTEGER NOT NULL,
            sources TEXT NOT NULL, state TEXT NOT NULL, task_id TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, settled_at REAL NOT NULL DEFAULT 0, UNIQUE(route,through_seq));
        CREATE TABLE IF NOT EXISTS cognition_admin_operations (
            request_id TEXT PRIMARY KEY, scope TEXT NOT NULL, fingerprint TEXT NOT NULL,
            memory_id TEXT NOT NULL, revision INTEGER NOT NULL, operation TEXT NOT NULL,
            reason TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS cognition_imports (
            id INTEGER PRIMARY KEY, target_table TEXT NOT NULL, target_id TEXT NOT NULL,
            legacy_table TEXT NOT NULL, legacy_key TEXT NOT NULL, legacy_hash TEXT NOT NULL,
            mapped_kind TEXT NOT NULL DEFAULT '', imported_at REAL NOT NULL,
            UNIQUE(legacy_table,legacy_key,legacy_hash));
        CREATE TABLE IF NOT EXISTS memory_edges (
            id INTEGER PRIMARY KEY, src_id TEXT NOT NULL, dst_id TEXT NOT NULL,
            relation TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1,
            created_at REAL NOT NULL, UNIQUE(src_id,dst_id,relation));
    """)
    with db:
        fields = {row[1] for row in db.execute("PRAGMA table_info(cognition)")}
        for field, declaration in {
            "share_level": "INTEGER NOT NULL DEFAULT 0",
            "content_class": "TEXT NOT NULL DEFAULT 'normal'",
            "visibility": "TEXT NOT NULL DEFAULT 'scene'",
        }.items():
            if field not in fields:
                db.execute(f"ALTER TABLE cognition ADD COLUMN {field} {declaration}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_cognition_episode_share "
                   "ON cognition(kind,share_level,content_class,status)")
        fields = {row[1] for row in db.execute("PRAGMA table_info(cognition_batches)")}
        for field, declaration in {
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "dispatched_at": "REAL NOT NULL DEFAULT 0",
            "retry_once": "INTEGER NOT NULL DEFAULT 0",
            "last_error": "TEXT NOT NULL DEFAULT ''",
            "routes": "TEXT NOT NULL DEFAULT '[]'",
        }.items():
            if field not in fields:
                db.execute(f"ALTER TABLE cognition_batches ADD COLUMN {field} {declaration}")
    native_reflection.initialize(db)


def bounded(value, limit, field):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or SECRET.search(value):
        raise ValueError(f"bounded credential-free {field} required")
    return value.strip()


def number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("bounded finite cognition weight required")
    return float(value)


def workflow_strength(row, now=None):
    """Return the read-only workflow candidate weight.

    Listing or indexing a workflow never changes its counters.  Only the
    explicit ``workflow_used`` mutation reinforces it.  The formula is kept
    bounded and deterministic so prompt ranking has one inspectable contract.
    """
    now = time.time() if now is None else now
    try:
        salience = max(0.0, min(1.0, float(row["salience"] or .5)))
        uses = max(0, int(row["uses"] or 0))
        successes = max(0, min(uses, int(row["successes"] or 0)))
        last_used = float(row["last_used"] or 0)
    except (KeyError, TypeError, ValueError, OverflowError):
        return WORKFLOW_MIN_WEIGHT
    age_days = max(0.0, (now - last_used) / 86400.0) if last_used > 0 else 30.0
    decay = math.pow(.5, age_days / WORKFLOW_HALF_LIFE_DAYS)
    success_ratio = successes / max(1, uses)
    usage_bonus = min(.35, math.log1p(uses) / math.log(51) * .35)
    value = salience * (.5 + .5 * success_ratio) * decay + usage_bonus
    return max(WORKFLOW_MIN_WEIGHT, min(WORKFLOW_MAX_WEIGHT, value))


def owner_ids(config):
    values = set()
    for key in ("admin_ids", "memory_private_peers"):
        values.update(str(value) for value in (config or {}).get(key, []) if str(value).isdigit())
    return values


def owner_sessions(config):
    values = {"soyo-owner"}
    values.update(str(value) for value in ((config or {}).get("owner_sessions") or []))
    values.update(str(value) for value in (((config or {}).get("collaborator") or {}).get("owner_sessions") or []))
    return values


def domain_of(config, route):
    """Return the durable memory domain for a real scene/route."""
    if route == OWNER:
        return OWNER
    if isinstance(route, str) and route.startswith("qq-private-"):
        return OWNER if route.removeprefix("qq-private-") in owner_ids(config) else route
    match = WEB_ROUTE.fullmatch(route) if isinstance(route, str) else None
    if match and match.group(1) in owner_sessions(config):
        return OWNER
    return route


def domain_routes(config, domain):
    """Every corpus route that contributes sources to a domain."""
    if domain != OWNER:
        return [domain]
    routes = ["qq-private-" + peer for peer in sorted(owner_ids(config))]
    routes += ["dsh-owner:" + session for session in sorted(owner_sessions(config))]
    return routes


def resolve(config, route):
    if not isinstance(route, str) or not route:
        raise ValueError("native memory route required")
    domain = domain_of(config, route)
    if domain == OWNER:
        return OWNER, domain_routes(config, OWNER)
    if QQ_ROUTE.fullmatch(route):
        return route, [route]
    if WEB_ROUTE.fullmatch(route):
        # An unknown Web session is not a silent owner alias.
        raise ValueError("unadmitted owner Web memory route")
    raise ValueError("native memory route required")


def source_rows(db, route, seqs, *, allow_public_groups=False):
    """Verify exact corpus sources.  ``route`` may be a domain route list."""
    routes = list(route) if isinstance(route, (list, tuple, set)) else [route]
    if not isinstance(seqs, list) or not 1 <= len(seqs) <= 64 or any(type(seq) is not int or seq < 1 for seq in seqs):
        raise ValueError("exact corpus source ids required")
    seqs = sorted(set(seqs))
    found = {row["seq"]: row for row in db.execute(
        "SELECT m.seq,m.route,m.body,CASE WHEN json_valid(m.body) THEN EXISTS ("
        "SELECT 1 FROM message_flags f WHERE f.route=m.route AND f.flag='recalled' "
        "AND f.event_id=CAST(json_extract(m.body,'$.event_id') AS TEXT)) END AS recalled "
        "FROM messages m WHERE m.seq IN (" + ",".join("?" for _ in seqs) + ")", seqs)}
    rows = []
    for seq in seqs:
        row = found.get(seq)
        if not row or (row["route"] not in routes and not (
                allow_public_groups and row["route"].startswith("qq-group-") and QQ_ROUTE.fullmatch(row["route"]))):
            raise ValueError("cognition source belongs to a different scene or is absent")
        value = json.loads(row["body"])
        if row["recalled"]:
            raise ValueError("recalled source cannot support cognition")
        rows.append({"seq": seq, "route": row["route"], "event_id": value["event_id"],
                     "sender_id": value["sender_id"], "occurred_at": value.get("occurred_at"),
                     "text": str(value.get("text") or "")[:1200]})
    return rows


def person_sources(db, routes, row, person_id):
    if row["visibility"] not in {"private", "shareable"} or row["kind"] not in {"person", "fact"}:
        return []
    try:
        sources = source_rows(db, routes, json.loads(row["sources"]),
                              allow_public_groups=row["visibility"] == "shareable")
    except (ValueError, KeyError, TypeError):
        return []
    return sources if all(str(source["sender_id"]) == person_id for source in sources) else []


def _scopes(domain, routes):
    values = [domain]
    if domain == OWNER:
        values += [route for route in routes if route != domain]
    return sorted(set(values))


def invalidate_recalled(db, route, now, routes=None):
    routes = list(routes) if routes is not None else (list(route) if isinstance(route, (list, tuple, set)) else [route])
    domain = route if isinstance(route, str) else OWNER
    person = domain.removeprefix("person:") if domain.startswith("person:") else None
    scopes = _scopes(domain, routes)
    rows = db.execute("SELECT id,scope,sources,revision,body,status FROM cognition WHERE scope IN (" +
                      ",".join("?" for _ in scopes) + ") AND status NOT IN ('withdrawn','forgotten')", scopes).fetchall()
    # Check only source identity and recall flags. Full message bodies are not
    # needed to invalidate a record, and may contain large media metadata.
    parsed, wanted = [], set()
    for row in rows:
        try:
            refs = json.loads(row["sources"])
        except (TypeError, ValueError):
            refs = []
        # Imported legacy rows have no corpus source list; they are corrected or
        # forgotten explicitly, never silently withdrawn by a route scan.
        if not refs:
            continue
        valid = (isinstance(refs, list) and 1 <= len(refs) <= 64
                 and all(type(seq) is int and seq >= 1 for seq in refs))
        if valid:
            wanted.update(refs)
        parsed.append((row, sorted(set(refs)) if valid else None))
    found = {}
    ordered = sorted(wanted)
    for start in range(0, len(ordered), 400):
        chunk = ordered[start:start + 400]
        found.update({item["seq"]: item for item in db.execute(
            "WITH sources AS MATERIALIZED (SELECT seq,route,sender,"
            "CASE WHEN json_valid(body) THEN json_extract(body,'$.event_id') END AS event_id "
            "FROM messages WHERE seq IN (" + ",".join("?" for _ in chunk) + ")) "
            "SELECT sources.*,EXISTS(SELECT 1 FROM message_flags f WHERE f.route=sources.route "
            "AND f.event_id=CAST(sources.event_id AS TEXT) AND f.flag='recalled') AS recalled FROM sources", chunk)})
    count = 0
    for row, refs in parsed:
        def missing(seq):
            item = found.get(seq)
            if item is None or not item["event_id"] or item["recalled"]:
                return True
            # Person scopes are keyed by author, not by the originating route.
            return item["sender"] != person if person is not None else item["route"] not in routes
        withdraw = refs is None or any(missing(seq) for seq in refs)
        if not withdraw:
            continue
        revision = row["revision"] + 1
        db.execute("UPDATE cognition SET status='withdrawn',revision=?,updated_at=? WHERE id=?", (revision, now, row["id"]))
        db.execute("INSERT INTO cognition_revisions(memory_id,revision,body,status,sources,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                   (row["id"], revision, row["body"], "withdrawn", row["sources"], "source-recalled-or-unavailable", now))
        count += 1
    return count


def find_existing(db, domain, routes, kind, key):
    scopes = _scopes(domain, routes)
    return db.execute("SELECT * FROM cognition WHERE kind=? AND key=? AND scope IN (" +
                      ",".join("?" for _ in scopes) + ") ORDER BY (scope=?) DESC LIMIT 1",
                      (kind, key, *scopes, domain)).fetchone()


def _find_scope(db, scope, kind, key):
    return db.execute("SELECT * FROM cognition WHERE scope=? AND kind=? AND key=?",
                      (scope, kind, key)).fetchone()


def _due_rows(db, routes, after):
    rows = db.execute("SELECT seq,route,body FROM messages WHERE route IN (" +
                      ",".join("?" for _ in routes) + ") AND seq>? "
                      "AND COALESCE(json_extract(body,'$.historical'),0)=0 "
                      "AND trim(COALESCE(json_extract(body,'$.text'),''))<>'' "
                      "AND NOT EXISTS (SELECT 1 FROM message_flags WHERE message_flags.route=messages.route AND "
                      "message_flags.event_id=json_extract(messages.body,'$.event_id') AND flag='recalled') "
                      "ORDER BY seq LIMIT 48", (*routes, after)).fetchall()
    return rows


def _minimum(config, route):
    base = 24 if route.startswith("qq-private-") or route == OWNER else 10
    return max(2, min(48, int(config.get("cognition_min_sources", base) or base)))


def _after_seq(db, config, domain):
    return max(int(config.get("cognition_start_seq", 0)), db.execute(
        "SELECT COALESCE(MAX(through_seq),0) FROM cognition_batches WHERE route=? "
        "AND state IN ('applied','discarded')", (domain,)).fetchone()[0])


def _batch_view(db, route, batch, config, routes):
    seqs = json.loads(batch["sources"])
    return {"state": "prepared", "batch_id": batch["id"], "scene": route, "routes": routes,
            "sources": source_rows(db, routes, seqs),
            "role_sources": native_reflection.sources(db, routes, seqs, batch["created_at"]),
            "current": context(db, route, "", time.time(), config),
            "inactive": [dict(row) for row in db.execute(
                "SELECT id,kind,key,status,revision FROM cognition WHERE scope=? AND "
                "status IN ('expired','withdrawn','forgotten') ORDER BY updated_at DESC LIMIT 24", (route,))],
            "attempts": batch["attempts"] if "attempts" in batch.keys() else 0,
            "kind": "semantic-input-not-a-derived-summary"}


def _revive(db, routes, batch, now, *, retry=False):
    """Drop recalled sources from a retry and keep the usable remainder."""
    seqs = json.loads(batch["sources"])
    usable = []
    for seq in seqs:
        try:
            source_rows(db, routes, [seq])
        except ValueError:
            continue
        usable.append(seq)
    if not usable:
        db.execute("UPDATE cognition_batches SET state='discarded',settled_at=?,last_error=?,sources='[]' WHERE id=?",
                   (now, "all-sources-withdrawn", batch["id"]))
        return None
    if usable != seqs:
        db.execute("UPDATE cognition_batches SET sources=? WHERE id=?", (json.dumps(usable), batch["id"]))
    if retry:
        db.execute("UPDATE cognition_batches SET state='prepared',task_id='',last_error='' WHERE id=?",
                   (batch["id"],))
    return db.execute("SELECT * FROM cognition_batches WHERE id=?", (batch["id"],)).fetchone()


def _pending_batch(db, domain, after):
    return db.execute("SELECT * FROM cognition_batches WHERE route=? AND through_seq>? "
                      "AND state IN ('prepared','dispatched','failed') ORDER BY through_seq LIMIT 1",
                      (domain, after)).fetchone()


def _retry_hold(batch, now, config, *, reclaim_stale=True):
    """One decision for polling and preparation, including forced/low-traffic kicks."""
    if batch['state'] == 'dispatched':
        dispatched = batch['dispatched_at'] if 'dispatched_at' in batch.keys() else 0
        age = now - float(dispatched or batch['created_at'])
        limit = max(60, min(86400, int(config.get('cognition_batch_stale_seconds', 900) or 900)))
        if not reclaim_stale or age < limit:
            return {'state': 'in_flight', 'reason': 'dispatched', 'batch_id': batch['id'],
                    'task_id': batch['task_id'], 'stale_seconds': round(age, 1)}
    # Old workers also incremented attempts on revival. Keep their conservative
    # count so a long-running incident cannot buy another round after upgrade.
    attempts = batch['attempts']
    if attempts >= MAX_ROLL_ATTEMPTS:
        # Only the offline operator can grant one more dispatch. Never reset
        # historical counters or renew the allowance on a gateway reconnect.
        if 'retry_once' in batch.keys() and batch['retry_once'] == 1:
            return None
        return {'state': 'not_due', 'reason': 'retry-exhausted', 'batch_id': batch['id'], 'attempts': attempts}
    if attempts and batch['state'] == 'failed':
        retry_at = batch['settled_at'] + ROLL_RETRY_SECONDS * 2 ** (attempts - 1)
        if now < retry_at:
            return {'state': 'not_due', 'reason': 'retry-backoff', 'batch_id': batch['id'],
                    'attempts': attempts, 'retry_at': retry_at}
    return None


def prepare(db, route, args, config):
    domain, routes = resolve(config, route)
    now = time.time()
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    invalidate_recalled(db, domain, now, routes)
    after = _after_seq(db, config, domain)
    pending = _pending_batch(db, domain, after)
    if pending:
        hold = _retry_hold(pending, now, config, reclaim_stale=args.get('reclaim_stale') is True)
        if hold:
            return hold
        revived = _revive(db, routes, pending, now, retry=pending['state'] != 'prepared')
        if revived:
            return _batch_view(db, domain, revived, config, routes)
        # All sources were withdrawn. Re-evaluate the next range on another tick.
        return {'state': 'not_due', 'reason': 'all-sources-withdrawn'}
    rows = _due_rows(db, routes, after)
    seqs = []
    for row in rows:
        value = json.loads(row["body"])
        if value.get("historical") or not str(value.get("text") or "").strip():
            continue
        seqs.append(row["seq"])
    minimum = _minimum(config, domain)
    if not seqs or len(seqs) < minimum and args.get("force") is not True:
        return {"state": "not_due", "new_sources": len(seqs), "minimum": minimum,
                "oldest_pending_at": _oldest_pending(db, routes, after)}
    through = rows[-1]["seq"]
    batch_id = hashlib.sha256(json.dumps([domain, after, through], separators=(",", ":")).encode()).hexdigest()
    db.execute("INSERT INTO cognition_batches(id,route,after_seq,through_seq,sources,state,created_at,routes) "
               "VALUES(?,?,?,?,?,'prepared',?,?)",
               (batch_id, domain, after, through, json.dumps(seqs), now, json.dumps(routes)))
    batch = db.execute("SELECT * FROM cognition_batches WHERE id=?", (batch_id,)).fetchone()
    return _batch_view(db, domain, batch, config, routes)


def _oldest_pending(db, routes, after):
    row = db.execute("SELECT MIN(CAST(json_extract(body,'$.occurred_at') AS REAL)) FROM messages WHERE route IN (" +
                     ",".join("?" for _ in routes) + ") AND seq>? "
                     "AND trim(COALESCE(json_extract(body,'$.text'),''))<>''", (*routes, after)).fetchone()
    return row[0] if row and row[0] else None


def due(db, route, args, config):
    domain, routes = resolve(config, route)
    now = time.time()
    after = _after_seq(db, config, domain)
    rows = _due_rows(db, routes, after)
    pending = _pending_batch(db, domain, after)
    oldest = _oldest_pending(db, routes, after)
    age = max(0.0, now - float(oldest)) if oldest else 0.0
    window = max(300, min(7 * 86400, int(config.get("cognition_roll_seconds", 3600) or 3600)))
    idle = max(window, min(30 * 86400, int(config.get("cognition_idle_seconds", 6 * 3600) or 6 * 3600)))
    minimum = _minimum(config, domain)
    state, reason = "not_due", "waiting"
    if pending:
        state, reason = 'due', {'prepared': 'prepared-retry', 'failed': 'failed-retry',
                                'dispatched': 'stale-dispatch'}[pending['state']]
    elif len(rows) >= minimum:
        state, reason = "due", "threshold"
    elif len(rows) >= 2 and age >= window:
        state, reason = "due", "window"
    elif len(rows) >= 1 and age >= idle:
        state, reason = "due", "idle"
    hold = _retry_hold(pending, now, config) if pending else None
    return {"state": state, "reason": reason, "domain": domain, "new_sources": len(rows),
            "minimum": minimum, "oldest_pending_at": oldest, "oldest_pending_age_seconds": round(age, 1),
            "window_seconds": window, "idle_seconds": idle,
            "batch_id": pending["id"] if pending else None,
            "batch_state": pending["state"] if pending else None,
            "attempts": pending["attempts"] if pending else 0, **(hold or {})}


def apply_batch(db, route, sender, args, config):
    domain, routes = resolve(config, route)
    batch_id = bounded(args.get("batch_id"), 64, "batch id")
    batch = db.execute("SELECT * FROM cognition_batches WHERE id=? AND route=?", (batch_id, domain)).fetchone()
    if not batch:
        raise ValueError("native cognition batch is not bound to this scene")
    if batch["state"] == "applied":
        return {"state": "duplicate", "batch_id": batch_id}
    if batch["state"] == "discarded":
        raise ValueError("native cognition batch was discarded after source withdrawal")
    if 'task_id' in args and args['task_id'] != batch['task_id']:
        raise ValueError('native cognition task no longer owns this batch')
    payload = args.get("payload")
    if isinstance(payload, str):
        if len(payload) > 24000:
            raise ValueError("bounded semantic payload required")
        payload = json.loads(payload)
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or len(entries) > 24:
        raise ValueError("bounded native semantic entries required")
    admitted = set(json.loads(batch["sources"]))
    source_rows(db, routes, sorted(admitted))  # Recheck recalls after the model worked.
    now = time.time()
    created = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("kind") not in KINDS:
            raise ValueError("supported cognition kind required")
        kind = entry["kind"]
        key = bounded(entry.get("key"), 160, "memory key")
        body = bounded(entry.get("body"), 4000, "memory body")
        refs = entry.get("sources")
        actual = source_rows(db, routes, refs)
        if not {row["seq"] for row in actual}.issubset(admitted):
            raise ValueError("semantic sources were not in the admitted batch")
        senders = {str(row["sender_id"]) for row in actual}
        person_id = str(entry.get("person_id") or "").strip()
        if person_id:
            if kind not in {"person", "fact"}:
                raise ValueError("person_id requires a person or fact entry")
            if not re.fullmatch(r"\d{5,12}", person_id):
                raise ValueError("numeric person id required")
            if senders != {person_id}:
                raise ValueError("person memory must be sourced only from that person")
            scope = "person:" + person_id
            visibility = str(entry.get("visibility") or "private").strip()
            if visibility not in {"private", "shareable"}:
                raise ValueError("bounded person visibility required")
        else:
            # A person entry without an explicit person_id is a scene-local
            # observation, never a cross-group profile.  This keeps a model
            # omission from failing (and looping) the whole batch.
            scope = domain
            visibility = "scene"
        share_level = 0
        content_class = "normal"
        if kind == "episode":
            raw_share = entry.get("share_level", 1)
            if type(raw_share) is not int or raw_share not in (0, 1, 2):
                raise ValueError("episode share_level must be 0, 1, or 2")
            share_level = raw_share
            content_class = str(entry.get("content_class") or "normal").strip()
            if content_class not in {"normal", "nsfw"}:
                raise ValueError("episode content_class must be normal or nsfw")
        role_refs = native_reflection.admit(db, domain, batch, entry, routes)
        confidence = number(entry.get("confidence", .5), 0, 1)
        salience = number(entry.get("salience", .5), 0, 1)
        identity = hashlib.sha256(json.dumps([scope, kind, key], separators=(",", ":")).encode()).hexdigest()
        previous = _find_scope(db, scope, kind, key) if person_id else find_existing(db, domain, routes, kind, key)
        if previous and previous["status"] in {"forgotten", "withdrawn"}:
            raise ValueError("COGNITION_TOMBSTONE: only an explicit source-bound correction can restore this memory")
        if previous and (type(entry.get('expected_revision')) is not int or entry.get("expected_revision") != previous["revision"]):
            raise ValueError("COGNITION_CONFLICT: reload the memory revision")
        revision = previous["revision"] + 1 if previous else 1
        if previous:
            identity = previous["id"]
        support = {row["event_id"] for row in actual}
        promoted_kind = kind in {"episode", "emotion", "self", "knowledge"}
        promoted_person = kind == "person" and confidence >= .7
        status = "promoted" if promoted_kind or promoted_person or len(support) >= 2 and confidence >= .7 else "candidate"
        expires = number(entry.get("ttl_seconds", 0), 0, 365 * 86400)
        model = bounded(str(args.get("source_model") or "native-executor"), 100, "source model")
        refs_json = json.dumps(sorted({row["seq"] for row in actual}))
        db.execute("INSERT INTO cognition(id,scope,kind,key,body,status,confidence,salience,sources,revision,model,created_at,updated_at,expires_at,share_level,content_class,visibility) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET scope=excluded.scope,body=excluded.body,status=excluded.status,"
                   "confidence=excluded.confidence,salience=excluded.salience,sources=excluded.sources,revision=excluded.revision,"
                   "model=excluded.model,updated_at=excluded.updated_at,expires_at=excluded.expires_at,"
                   "share_level=excluded.share_level,content_class=excluded.content_class,visibility=excluded.visibility",
                   (identity, scope, kind, key, body, status, confidence, salience, refs_json, revision, model,
                    previous["created_at"] if previous else now, now, now + expires if expires else 0,
                    share_level, content_class, visibility))
        db.execute("INSERT INTO cognition_revisions(memory_id,revision,body,status,sources,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                   (identity, revision, body, status, refs_json, "executor-semantic-settlement", now))
        if person_id:
            display_name = str(entry.get("display_name") or "").strip()[:80]
            understanding = body if kind == "person" or key in {"profile", "summary"} else ""
            db.execute("INSERT INTO people(person_id,scope,display_name,understanding,trust,source,updated_at) "
                       "VALUES(?, 'person', ?, ?, 0.5, 'cognition-person', ?) "
                       "ON CONFLICT(person_id) DO UPDATE SET scope='person',"
                       "display_name=CASE WHEN excluded.display_name<>'' THEN excluded.display_name ELSE people.display_name END,"
                       "understanding=CASE WHEN excluded.understanding<>'' THEN excluded.understanding ELSE people.understanding END,"
                       "source='cognition-person',updated_at=excluded.updated_at",
                       (person_id, display_name, understanding, now))
        if role_refs:
            db.execute('INSERT INTO cognition_role_sources(memory_id,revision,refs) VALUES(?,?,?)',
                       (identity, revision, json.dumps(role_refs)))
        created.append({"id": identity, "kind": kind, "status": status, "revision": revision,
                        "source_count": len(actual)})
    db.execute("UPDATE cognition_batches SET state='applied',settled_at=?,last_error='' WHERE id=?", (now, batch_id))
    return {"state": "applied", "batch_id": batch_id, "records": created, "legacy_imported": False,
            "platform_sends": 0, "domain": domain}


def mutate(db, route, args, config=None, *, operator=False):
    domain, routes = resolve(config or {}, route)
    scopes = _scopes(domain, routes)
    row = db.execute("SELECT * FROM cognition WHERE id=? AND scope IN (" + ",".join("?" for _ in scopes) +
                     ") ORDER BY (scope=?) DESC LIMIT 1", (args.get("id"), *scopes, domain)).fetchone()
    if not row or type(args.get('expected_revision')) is not int or args.get("expected_revision") != row["revision"]:
        raise ValueError("COGNITION_CONFLICT: exact scene/revision required")
    if not operator and domain != OWNER:
        sender = str(args.get('sender_id') or '')
        owners = owner_ids(config)
        refs = json.loads(row['sources'])
        authors = db.execute('SELECT seq,sender FROM messages WHERE route IN (' +
                             ','.join('?' for _ in routes) + ') AND seq IN (' +
                             ','.join('?' for _ in refs) + ')',
                             (*routes, *refs)).fetchall() if refs else []
        if sender not in owners and (not authors or len(authors) != len(set(refs)) or
                                     any(source['sender'] != sender for source in authors)):
            raise ValueError('COGNITION_PERMISSION: only the source author or deployment owner may correct/forget this memory')
    action = args["action"]
    now = time.time()
    if action == "workflow_used":
        if row["kind"] != "workflow":
            raise ValueError("workflow identity required")
        if row["status"] in {"forgotten", "withdrawn"} or row["expires_at"] and row["expires_at"] <= now:
            raise ValueError("inactive workflow cannot be reinforced")
        succeeded = args.get("success") is True
        db.execute("UPDATE cognition SET uses=uses+1,successes=successes+?,last_used=? WHERE id=?",
                   (int(succeeded), now, row["id"]))
        updated = db.execute("SELECT * FROM cognition WHERE id=?", (row["id"],)).fetchone()
        return {"state": "workflow_usage_recorded", "success": succeeded,
                "uses": updated["uses"], "successes": updated["successes"],
                "effective_weight": round(workflow_strength(updated, now), 4)}
    reason = bounded(args.get("reason"), 500, "correction reason")
    status = "forgotten" if action == "forget_memory" else "promoted"
    body = row["body"] if action == "forget_memory" else bounded(args.get("body"), 4000, "corrected body")
    refs = row["sources"]
    if action != "forget_memory":
        actual = source_rows(db, routes, args.get("sources"))
        refs = json.dumps([source["seq"] for source in actual])
    revision = row["revision"] + 1
    db.execute("UPDATE cognition SET scope=?,body=?,status=?,sources=?,revision=?,updated_at=? WHERE id=?",
               (domain, body, status, refs, revision, now, row["id"]))
    db.execute("INSERT INTO cognition_revisions(memory_id,revision,body,status,sources,reason,created_at) VALUES(?,?,?,?,?,?,?)",
               (row["id"], revision, body, status, refs, reason, now))
    return {"state": status, "id": row["id"], "revision": revision, "old_revision_retained": True,
            "domain": domain}


def mutate_operator(db, route, args, config=None):
    """Only the dedicated authenticated Host admin subprocess calls this entry."""
    config = config or {}
    domain, routes = resolve(config, route)
    request = args.get('request_id')
    if not isinstance(request, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', request):
        raise ValueError('bounded native operation identity required')
    if args.get('action') not in {'correct_memory', 'forget_memory'}:
        raise ValueError('bounded operator memory action required')
    fingerprint = hashlib.sha256(json.dumps({key: args.get(key) for key in ('action', 'id', 'expected_revision', 'reason', 'body', 'sources')},
                                           sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    prior = db.execute('SELECT * FROM cognition_admin_operations WHERE request_id=?', (request,)).fetchone()
    if prior:
        if prior['scope'] != domain or prior['fingerprint'] != fingerprint:
            raise ValueError('COGNITION_OPERATION_CONFLICT: an operation id cannot change its intent')
        return {**json.loads(prior['result']), 'duplicate': True}
    result = mutate(db, route, args, config, operator=True)
    if args['action'] == 'correct_memory':
        db.execute("UPDATE cognition SET model='owner-ui-verbatim-correction' WHERE id=? AND scope=?",
                   (result['id'], domain))
    db.execute('INSERT INTO cognition_admin_operations(request_id,scope,fingerprint,memory_id,revision,operation,reason,result,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
               (request, domain, fingerprint, result['id'], result['revision'], args['action'],
                args['reason'], json.dumps(result), time.time()))
    return {**result, 'duplicate': False, 'model_calls': 0, 'platform_sends': 0}


def context(db, route, query="", now=None, config=None, *, readonly=False):
    now = time.time() if now is None else now
    if config is not None:
        domain, routes = resolve(config, route)
    else:
        domain, routes = route, [route]
    if not readonly:
        invalidate_recalled(db, domain, now, routes)
    scopes = _scopes(domain, routes)
    group = domain.startswith("qq-group-")
    rows = db.execute("SELECT * FROM cognition WHERE scope IN (" + ",".join("?" for _ in scopes) + ") "
                      "AND status IN ('candidate','promoted') AND (expires_at=0 OR expires_at>?) "
                      "AND NOT (? AND kind='episode' AND content_class='nsfw') "
                      "AND (instr(key,?)>0 OR instr(body,?)>0) "
                      "ORDER BY (scope=?) DESC,salience DESC,updated_at DESC LIMIT 48",
                      (*scopes, now, group, query, query, domain)).fetchall()
    values, seen = [], set()
    for row in rows:
        identity = (row["kind"], row["key"])
        if identity in seen:
            continue
        refs = json.loads(row["sources"])
        if readonly and refs:
            try:
                source_rows(db, routes, refs)
            except (ValueError, KeyError, TypeError):
                continue
        seen.add(identity)
        half_life = 1 if row["kind"] == "workflow" else 30
        age = max(0, (now - max(row["last_used"], row["updated_at"])) / 86400)
        weight = row["salience"] * math.pow(.5, age / half_life) + min(.35, math.log1p(row["uses"]) / math.log(51) * .35)
        if weight < .02 and row["kind"] not in {"self", "person"}:
            continue
        values.append({"id": row["id"], "kind": row["kind"], "key": row["key"], "body": row["body"][:1200],
                       "status": row["status"], "confidence": row["confidence"], "revision": row["revision"],
                       "source_seqs": refs, "effective_weight": round(weight, 4),
                       "attribution": native_reflection.attribution(db, row)})
        if len(values) >= 24:
            break
    return values


def maintain(db, now, config=None):
    """Source/TTL housekeeping only, never generate a pseudo-semantic summary."""
    scopes = [row[0] for row in db.execute("SELECT DISTINCT scope FROM cognition")]
    withdrawn = 0
    for scope in scopes:
        routes = domain_routes(config, scope) if config and scope == OWNER else ([scope] if scope != OWNER else None)
        if not routes:
            continue
        withdrawn += invalidate_recalled(db, scope, now, routes)
    expired = db.execute("SELECT * FROM cognition WHERE status IN ('candidate','promoted') AND expires_at>0 AND expires_at<=?", (now,)).fetchall()
    for row in expired:
        revision = row['revision'] + 1
        db.execute("UPDATE cognition SET status='expired',revision=?,updated_at=? WHERE id=?", (revision, now, row['id']))
        db.execute("INSERT INTO cognition_revisions(memory_id,revision,body,status,sources,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                   (row['id'], revision, row['body'], 'expired', row['sources'], 'ttl-expired', now))
    return {'state': 'completed', 'kind': 'source_bound_memory_maintenance', 'scopes_examined': len(scopes),
            'withdrawn': withdrawn, 'expired': len(expired), 'summaries_created': 0,
            'semantic_promotion': False, 'model_calls': 0, 'platform_sends': 0, 'legacy_imported': False}


def call(db, config, args):
    route = args["route_id"]
    domain, routes = resolve(config, route)
    action = args["action"]
    if action == "cognition_prepare":
        return prepare(db, route, args, config)
    if action == "cognition_due":
        return due(db, route, args, config)
    if action in {"cognition_dispatched", "cognition_failed", "cognition_status"}:
        batch = db.execute("SELECT * FROM cognition_batches WHERE route=? AND id=?",
                           (domain, args.get("batch_id"))).fetchone()
        if not batch:
            raise ValueError("native cognition batch is not bound to this scene")
        if action == "cognition_dispatched":
            task = bounded(args.get("task_id"), 80, "task identity")
            if not re.fullmatch(r"action-[0-9a-f-]{36}", task):
                raise ValueError("native action task identity required")
            # Claim before the model is allowed to run. Repeated notifications
            # and competing task IDs must never consume a second slot.
            db.execute("UPDATE cognition_batches SET state='dispatched',task_id=?,attempts=attempts+1,"
                       "dispatched_at=?,last_error='',retry_once=0 WHERE id=? AND state='prepared' "
                       "AND (attempts<? OR retry_once=1)",
                       (task, time.time(), batch['id'], MAX_ROLL_ATTEMPTS))
        if action == "cognition_failed":
            # The action report and roller monitor can both settle the same
            # attempt. A late report cannot reset the clock or fail its successor.
            db.execute("UPDATE cognition_batches SET state='failed',settled_at=?,last_error=? WHERE id=? "
                       "AND state IN ('prepared','dispatched') AND task_id=?",
                       (time.time(), str(args.get('reason') or 'executor-failed')[:240], batch['id'],
                        args.get('task_id', batch['task_id'])))
        row = db.execute("SELECT id,state,task_id,through_seq,attempts,last_error FROM cognition_batches WHERE id=?",
                         (batch["id"],)).fetchone()
        return {"batch_id": row["id"], "state": row["state"], "task_id": row["task_id"],
                "through_seq": row["through_seq"], "attempts": row["attempts"],
                "last_error": row["last_error"], "domain": domain}
    if action == "cognition_apply":
        return apply_batch(db, route, args["sender_id"], args, config)
    if action in {"correct_memory", "forget_memory", "workflow_used"}:
        return mutate(db, route, args, config)
    if action == "cognition_read":
        return {"state": "observed", "domain": domain, "memories": context(db, route, str(args.get("query") or "")[:160], config=config)}
    raise ValueError("unsupported native cognition action")
