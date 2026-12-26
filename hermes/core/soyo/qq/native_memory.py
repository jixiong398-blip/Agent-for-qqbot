# SPDX-License-Identifier: GPL-3.0-only
"""Explicit private corpus and memory bridge; never imports Hermes runtime.

Legacy knowledge is queried read-only, not automatically migrated. Unscoped
legacy facts/core memories are visible only to the configured private peer.
"""
from __future__ import annotations

import json
import hashlib
import sqlite3
import sys
import time
import os
import threading
import tempfile
from contextlib import contextmanager
from pathlib import Path

STICKER_SHELF = 60
STICKER_POOL = 30
STICKER_POOL_HOURS = 24 * 14

_initialized = set()
_schema_lock = threading.Lock()

if __package__:
    from .media_cache import lookup as cached_media, record as cache_record
    from .native_tools import read_media
    from . import native_cognition, native_goals, native_recall
else:
    # Native Host invokes this file as a subprocess, not as a package module.
    # The private worker environment intentionally strips ambient PYTHONPATH;
    # make the repository's core package root explicit for direct entrypoint
    # execution, matching the packaged Host spawn contract.
    _core_root = str(Path(__file__).resolve().parents[2])
    if _core_root not in sys.path:
        sys.path.insert(0, _core_root)
    from media_cache import lookup as cached_media, record as cache_record
    from native_tools import read_media
    import native_cognition
    import native_goals
    import native_recall

from soyo.platform import assert_private, private_fchmod, sync_directory


@contextmanager
def connect(config):
    path = Path(config["corpus_db"])
    if not path.is_absolute():
        raise ValueError("explicit corpus path required")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    path.chmod(0o600)
    db.row_factory = sqlite3.Row
    identity = (str(path), path.stat().st_ino)
    with _schema_lock:
        if identity not in _initialized:
            initialize(db)
            _initialized.add(identity)
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(db):
    """Run migrations once per database identity, not on every hot-path call."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY, route TEXT NOT NULL, event TEXT NOT NULL,
            sender TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(route,event));
        CREATE TABLE IF NOT EXISTS facts (
            scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
            source TEXT NOT NULL, PRIMARY KEY(scope,key));
        CREATE INDEX IF NOT EXISTS idx_messages_route_seq ON messages(route,seq);
        CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            route TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL, sender TEXT NOT NULL DEFAULT '',
            event_id TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
            platform_message_id TEXT NOT NULL DEFAULT '',
            occurred_at REAL NOT NULL, created_at REAL NOT NULL,
            UNIQUE(route, role, event_id));
        CREATE INDEX IF NOT EXISTS idx_turns_route_time ON turns(route, occurred_at, id);
        CREATE TABLE IF NOT EXISTS summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL,
            source_seq INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL,
            participants TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL,
            source_seqs TEXT NOT NULL DEFAULT '[]', revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS self_state (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, source TEXT NOT NULL,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS commitments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL,
            title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
            due_at REAL NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS action_reports (
            id TEXT PRIMARY KEY, route TEXT NOT NULL, kind TEXT NOT NULL,
            status TEXT NOT NULL, goal TEXT NOT NULL DEFAULT '',
            report TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
            kind TEXT NOT NULL, content TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS scene_state (
            route TEXT PRIMARY KEY, attentive INTEGER NOT NULL DEFAULT 0,
            silent_count INTEGER NOT NULL DEFAULT 0, episode_phase TEXT NOT NULL DEFAULT 'empty',
            turn_count INTEGER NOT NULL DEFAULT 0, decision_epoch INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fact_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
            key TEXT NOT NULL, value TEXT NOT NULL, source TEXT NOT NULL,
            source_event TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, expires_at REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_fact_revisions_scope_key ON fact_revisions(scope,key,id);
        CREATE TABLE IF NOT EXISTS people (
            person_id TEXT PRIMARY KEY, scope TEXT NOT NULL, display_name TEXT NOT NULL DEFAULT '',
            understanding TEXT NOT NULL, trust REAL NOT NULL DEFAULT 0.5,
            source TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS emotions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, mood TEXT NOT NULL,
            intensity REAL NOT NULL DEFAULT 0.5, reason TEXT NOT NULL DEFAULT '',
            lingering INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS platform_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, route TEXT NOT NULL DEFAULT '',
            event_id TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'observed',
            payload TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(account_id,event_id,event_type));
        CREATE TABLE IF NOT EXISTS message_flags (
            route TEXT NOT NULL, event_id TEXT NOT NULL, flag TEXT NOT NULL,
            value TEXT NOT NULL DEFAULT '1', created_at REAL NOT NULL,
            PRIMARY KEY(route,event_id,flag));
        CREATE TABLE IF NOT EXISTS outbound_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL,
            publication_id TEXT NOT NULL, platform_message_id TEXT NOT NULL,
            sender TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
            occurred_at REAL NOT NULL, created_at REAL NOT NULL,
             UNIQUE(route, platform_message_id));
        CREATE TABLE IF NOT EXISTS sticker_pool (
            fingerprint TEXT PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}',
            first_seen REAL NOT NULL, last_seen REAL NOT NULL, seen INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS stickers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            fingerprint TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}',
            note TEXT NOT NULL DEFAULT '', kept_at REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
            last_sent_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sticker_memory (
            fingerprint TEXT PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'kept', updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sticker_assets (
            asset_id TEXT PRIMARY KEY, kind TEXT NOT NULL, sha256 TEXT NOT NULL DEFAULT '',
            media_type TEXT NOT NULL DEFAULT '', byte_size INTEGER NOT NULL DEFAULT 0,
            storage_path TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sticker_asset_sources (
            asset_id TEXT NOT NULL, route TEXT NOT NULL, event_id TEXT NOT NULL, media_index INTEGER NOT NULL,
            ref TEXT NOT NULL DEFAULT '', first_seen REAL NOT NULL, last_seen REAL NOT NULL, seen INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(asset_id,route,event_id,media_index));
        CREATE TABLE IF NOT EXISTS sticker_candidates (
            candidate_id TEXT PRIMARY KEY, scope TEXT NOT NULL, asset_id TEXT NOT NULL,
            route TEXT NOT NULL, event_id TEXT NOT NULL, media_index INTEGER NOT NULL,
            looked INTEGER NOT NULL DEFAULT 0, evidence TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'available',
            first_seen REAL NOT NULL, last_seen REAL NOT NULL, seen INTEGER NOT NULL DEFAULT 1,
            UNIQUE(scope,route,event_id,media_index));
        CREATE INDEX IF NOT EXISTS idx_sticker_candidates_scene ON sticker_candidates(scope,route,state,last_seen);
        CREATE INDEX IF NOT EXISTS idx_messages_route_event_json ON messages(route,json_extract(body,'$.event_id'));
        CREATE TABLE IF NOT EXISTS sticker_send_receipts (
            publication_id TEXT PRIMARY KEY, platform_message_id TEXT NOT NULL, shelf_owner TEXT NOT NULL,
            asset_id TEXT NOT NULL, counted_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sticker_shelf (
            shelf_owner TEXT NOT NULL, name TEXT NOT NULL, asset_id TEXT NOT NULL, note TEXT NOT NULL,
             origin TEXT NOT NULL DEFAULT 'candidate', metadata TEXT NOT NULL DEFAULT '{}', kept_at REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
            last_sent_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(shelf_owner,name), UNIQUE(shelf_owner,asset_id));
    """)
    if "scope" not in {row[1] for row in db.execute("PRAGMA table_info(self_state)")}:
        db.execute("ALTER TABLE self_state ADD COLUMN scope TEXT NOT NULL DEFAULT 'owner'")
        db.commit()
    if "platform_message_id" not in {row[1] for row in db.execute("PRAGMA table_info(turns)")}:
        db.execute("ALTER TABLE turns ADD COLUMN platform_message_id TEXT NOT NULL DEFAULT ''")
        db.commit()
    # Candidate recall must not parse every message body on every QQ turn.
    # Materialize the searchable text (and the historical flag) once; the
    # migration scans the table a single time on old databases.
    message_fields = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
    if "text" not in message_fields:
        db.execute("ALTER TABLE messages ADD COLUMN text TEXT NOT NULL DEFAULT ''")
        message_fields.add("text")
        db.execute("UPDATE messages SET text=COALESCE(json_extract(body,'$.text'),'')")
        db.commit()
    if "historical" not in message_fields:
        db.execute("ALTER TABLE messages ADD COLUMN historical INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE messages SET historical=CASE WHEN COALESCE(json_extract(body,'$.historical'),0)=1 THEN 1 ELSE 0 END")
        db.commit()
    # A covering index keeps candidate recall from doing one random table read
    # per message in the scene; body is fetched only for the bounded result.
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_route_text "
               "ON messages(route,historical,seq,text)")
    db.commit()
    fields = {row[1] for row in db.execute("PRAGMA table_info(summaries)")}
    for field, declaration in {"source_seqs": "TEXT NOT NULL DEFAULT '[]'", "revision": "INTEGER NOT NULL DEFAULT 1"}.items():
        if field not in fields:
            db.execute(f"ALTER TABLE summaries ADD COLUMN {field} {declaration}")
            db.commit()
    for table in ("stickers", "sticker_memory"):
        if "scope" not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
            # The old shelf had no scope column and was owner-visible.
            db.execute(f"ALTER TABLE {table} ADD COLUMN scope TEXT NOT NULL DEFAULT 'public'")
    if 'metadata' not in {row[1] for row in db.execute('PRAGMA table_info(sticker_shelf)')}:
        db.execute("ALTER TABLE sticker_shelf ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
    _migrate_legacy_stickers(db)
    native_cognition.initialize(db)
    native_goals.initialize(db)
    db.commit()


def record(config, envelope):
    with connect(config) as db:
        return record_in(db, envelope, config)


def record_in(db, envelope, config=None):
        # QQ can reuse a message id. Keep legacy rows intact, but use the
        # original send time in all newly persisted identities.
        old = db.execute("SELECT body FROM messages WHERE route=? AND event=?",
                         (envelope["route_id"], envelope["event_id"])).fetchone()
        if old and int(json.loads(old[0]).get("occurred_at", 0)) == int(envelope["occurred_at"]):
            _observe_sticker_pool(db, envelope, float(envelope.get("occurred_at") or time.time()), config)
            return False
        identity = hashlib.sha256(json.dumps([envelope["route_id"], envelope["event_id"],
                                              int(envelope["occurred_at"])], separators=(",", ":")).encode()).hexdigest()
        body = json.dumps(envelope, ensure_ascii=False)
        db.execute("INSERT OR IGNORE INTO messages(route,event,sender,body,text,historical) VALUES(?,?,?,?,?,?)",
                   (envelope["route_id"], identity, envelope["sender_id"],
                      body, str(envelope.get("text") or ""),
                      1 if envelope.get("historical") else 0))
        inserted = db.execute("SELECT changes()").fetchone()[0] == 1
        if inserted:
            _observe_sticker_pool(db, envelope, float(envelope.get("occurred_at") or time.time()), config)
        return inserted


def _media_metadata(item):
    metadata = item.get("metadata") if isinstance(item, dict) else {}
    return metadata if isinstance(metadata, dict) else {}


def _migrate_legacy_stickers(db):
    """Copy legacy shelf rows into the scoped asset projection once."""
    rows = db.execute(
        "SELECT name,fingerprint,kind,ref,metadata,note,kept_at,sent,last_sent_at,scope FROM stickers"
    ).fetchall()
    for row in rows:
        asset_id = str(row["fingerprint"] or "").strip()
        if not asset_id or not row["name"]:
            continue
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        if row["ref"] and not metadata.get("source_ref"):
            metadata["source_ref"] = str(row["ref"])[:2048]
        saved = metadata.get("saved_media") if isinstance(metadata, dict) else {}
        saved = saved if isinstance(saved, dict) else {}
        owner = str(row["scope"] or "public").strip() or "public"
        if owner == "public":
            owner = "owner"
        kept_at = float(row["kept_at"] or time.time())
        db.execute(
            "INSERT OR IGNORE INTO sticker_assets(asset_id,kind,sha256,media_type,byte_size,storage_path,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (asset_id, row["kind"], str(saved.get("sha256") or ""), str(saved.get("media_type") or ""),
             int(saved.get("bytes") or 0), str(saved.get("path") or ""), json.dumps(metadata, ensure_ascii=False), kept_at),
        )
        db.execute(
            "INSERT OR IGNORE INTO sticker_shelf(shelf_owner,name,asset_id,note,origin,metadata,kept_at,sent,last_sent_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (owner, row["name"], asset_id, row["note"] or "已整理", "legacy", json.dumps(metadata, ensure_ascii=False), kept_at,
             int(row["sent"] or 0), float(row["last_sent_at"] or 0)),
        )


def _sticker_fingerprint(item, config=None):
    metadata = _media_metadata(item)
    kind = str(metadata.get("sticker") or "")
    if kind not in {"custom", "market"}:
        return ""
    if kind == "market" and metadata.get("emoji_id"):
        return "market:" + str(metadata["emoji_id"])[:64]
    ref = str(item.get("ref") or "").rsplit("/", 1)[-1]
    stem = ref.rsplit(".", 1)[0]
    if len(stem) == 32 and all(c in "0123456789abcdefABCDEF" for c in stem):
        return "md5:" + stem.lower()
    if config and item.get("ref"):
        cached = cached_media(config, str(item["ref"]))
        if cached and cached.get("sha256"):
            return "sha256:" + str(cached["sha256"])[:64]
    # A cache race must not make a real custom sticker disappear from the
    # durable candidate pool.  The ref is only a provisional identity here;
    # keep still has to fetch bytes and replace the asset metadata with the
    # verified content hash before it can reach the shelf.
    if kind == "custom" and item.get("ref"):
        return "ref:" + hashlib.sha256(str(item["ref"]).encode("utf-8")).hexdigest()[:64]
    return ""


def _sticker_owner_group_routes(config):
    """Return explicitly bound owner-group route ids.

    ``owner_group_ids`` is the deployment-wide policy key.  The temporary
    ``sticker_owner_groups`` route list remains accepted for local migrations,
    but neither value is inferred from a sender or message text.
    """
    routes = {str(value) for value in config.get("sticker_owner_groups", [])}
    for value in config.get("owner_group_ids", []):
        text = str(value)
        routes.add(text if text.startswith("qq-group-") else "qq-group-" + text)
    return routes


def _sticker_owner_group(config, args):
    # A group binding never upgrades another member to an owner.
    admins = config.get('admin_ids', config.get('memory_private_peers', []))
    return (args.get('message_type') == 'group' and args.get('route_id') in _sticker_owner_group_routes(config)
            and str(args.get('sender_id') or '') in {str(value) for value in admins})


def _observe_sticker_pool(db, envelope, moment, config=None):
    """Persist only explicitly marked sticker media; photos never enter the pool."""
    if not _sticker_scope(config or {}, envelope):
        return
    scope = _sticker_scope(config or {}, envelope)
    for index, item in enumerate((envelope.get("media") or [])[:8]):
        if not isinstance(item, dict):
            continue
        fingerprint = _sticker_fingerprint(item, config)
        if not fingerprint:
            continue
        metadata = _media_metadata(item)
        encoded = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        asset_id = fingerprint
        db.execute("INSERT OR IGNORE INTO sticker_assets(asset_id,kind,metadata,created_at) VALUES(?,?,?,?)",
                   (asset_id, metadata.get("sticker"), encoded[:1600], moment))
        route = str(envelope.get("route_id") or "")[:300]
        event_id = str(envelope.get("event_id") or "")[:200]
        ref = str(item.get("ref") or "")[:2048]
        db.execute("INSERT INTO sticker_asset_sources(asset_id,route,event_id,media_index,ref,first_seen,last_seen,seen) VALUES(?,?,?,?,?,?,?,1) "
                   "ON CONFLICT(asset_id,route,event_id,media_index) DO UPDATE SET last_seen=excluded.last_seen,seen=seen+1,ref=excluded.ref",
                   (asset_id, route, event_id, index, ref, moment, moment))
        candidate_id = hashlib.sha256(json.dumps([scope, route, event_id, index, asset_id], separators=(",", ":")).encode()).hexdigest()
        shelf_owner = "owner" if _sticker_owner_group(config or {}, envelope) else scope
        already_shelved = db.execute(
            "SELECT 1 FROM sticker_shelf WHERE shelf_owner=? AND asset_id=? UNION "
            "SELECT 1 FROM stickers WHERE scope=? AND fingerprint=?",
            (shelf_owner, asset_id, shelf_owner, asset_id),
        ).fetchone()
        candidate_state = "kept" if already_shelved else "available"
        db.execute("INSERT INTO sticker_candidates(candidate_id,scope,asset_id,route,event_id,media_index,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?) "
                   "ON CONFLICT(scope,route,event_id,media_index) DO UPDATE SET last_seen=excluded.last_seen,seen=seen+1,state=CASE WHEN sticker_candidates.state='kept' THEN 'kept' ELSE excluded.state END",
                   (candidate_id, scope, asset_id, route, event_id, index, moment, moment))
        db.execute("UPDATE sticker_candidates SET state=? WHERE candidate_id=? AND state!='kept'",
                   (candidate_state, candidate_id))
        row = db.execute("SELECT seen FROM sticker_pool WHERE fingerprint=?", (fingerprint,)).fetchone()
        if row:
            db.execute("UPDATE sticker_pool SET last_seen=?,seen=seen+1,ref=?,label=?,metadata=? WHERE fingerprint=?",
                       (moment, str(item.get("ref") or "")[:2048], str(item.get("label") or "")[:80], encoded[:1600], fingerprint))
        else:
            db.execute("INSERT INTO sticker_pool(fingerprint,kind,ref,label,metadata,first_seen,last_seen,seen) VALUES(?,?,?,?,?,?,?,1)",
                       (fingerprint, metadata.get("sticker"), str(item.get("ref") or "")[:2048], str(item.get("label") or "")[:80], encoded[:1600], moment, moment))
    extra = db.execute("SELECT COUNT(*)-? FROM sticker_pool", (STICKER_POOL,)).fetchone()[0]
    if extra > 0:
        db.execute("DELETE FROM sticker_pool WHERE fingerprint IN (SELECT fingerprint FROM sticker_pool ORDER BY last_seen ASC LIMIT ?)", (extra,))


def _sticker_scope(config, args):
    route, sender = str(args.get("route_id") or ""), str(args.get("sender_id") or "")
    if route.startswith("qq-group-") and args.get('message_type') == 'group':
        return route
    owners = {str(value) for value in config.get('admin_ids', config.get('memory_private_peers', []))}
    if (args.get("message_type") == "private" and sender in owners
            and route == "qq-private-" + sender):
        return "owner"
    return ""


def _sticker_candidates(db, config, args, now):
    scope = _sticker_scope(config, args)
    if not scope:
        return []
    # The corpus, not the global popularity pool, proves which scene supplied
    # a candidate. A guessed fingerprint must never collect another scene's art.
    #
    # This used to join the corpus directly:
    #   JOIN messages m ON m.route=c.route AND json_extract(m.body,'$.event_id')=c.event_id
    # That join cannot use an index on the JSON path, so SQLite degraded it into
    # "for each candidate, scan every message of the route": 276 candidates over
    # 47k group messages, ~37s on the live corpus and rising with every message.
    # The worker was then killed by the Host's request timeout and the whole QQ
    # turn failed.  Resolve the corpus rows for the candidate window with one
    # bounded IN lookup first (covered by idx_messages_route_event_json) and keep
    # the same visibility rules explicitly: the newest non-historical row wins,
    # an event with no corpus row stays hidden, and a recalled row stays hidden.
    base_rows = db.execute(
        "SELECT c.candidate_id,c.asset_id,c.event_id,c.media_index,c.looked,c.last_seen,a.kind,s.ref "
        "FROM sticker_candidates c JOIN sticker_assets a ON a.asset_id=c.asset_id "
        "JOIN sticker_asset_sources s ON s.asset_id=c.asset_id AND s.route=c.route AND s.event_id=c.event_id AND s.media_index=c.media_index "
        "WHERE c.scope=? AND c.route=? AND c.state='available' AND c.last_seen>=? "
        "ORDER BY c.last_seen DESC LIMIT ?",
        (scope, args["route_id"], now-STICKER_POOL_HOURS*3600, STICKER_POOL)).fetchall()
    if not base_rows:
        return []
    event_ids = list(dict.fromkeys(str(row["event_id"]) for row in base_rows))
    bodies, historical = {}, set()
    for offset in range(0, len(event_ids), 256):
        chunk = event_ids[offset:offset + 256]
        marks = ",".join("?" for _ in chunk)
        for row in db.execute(
            "SELECT json_extract(body,'$.event_id') AS event_id,body,"
            "COALESCE(json_extract(body,'$.historical'),0) AS historical "
            f"FROM messages WHERE route=? AND json_extract(body,'$.event_id') IN ({marks}) ORDER BY seq",
            (args["route_id"], *chunk),
        ):
            event_id = row["event_id"]
            historical.add(event_id) if row["historical"] else historical.discard(event_id)
            bodies[event_id] = row["body"]
    recalled = {row[0] for row in db.execute(
        "SELECT event_id FROM message_flags WHERE route=? AND flag='recalled' AND event_id IN (" +
        ",".join("?" for _ in event_ids) + ")", (args["route_id"], *event_ids))}
    rows = []
    for row in base_rows:
        event_id = str(row["event_id"])
        if event_id in recalled or event_id not in bodies or event_id in historical:
            continue
        item = dict(row)
        item["body"] = bodies[event_id]
        rows.append(item)
    result = []
    for row in rows:
        visible_shelves = (scope, "owner") if _sticker_owner_group(config, args) else (scope,)
        marks = ",".join("?" for _ in visible_shelves)
        if db.execute(
            f"SELECT 1 FROM sticker_shelf WHERE asset_id=? AND shelf_owner IN ({marks}) "
            f"UNION SELECT 1 FROM stickers WHERE fingerprint=? AND scope IN ({marks})",
            (row["asset_id"], *visible_shelves, row["asset_id"], *visible_shelves),
        ).fetchone():
            continue
        envelope = json.loads(row["body"])
        media = envelope.get("media") or []
        item = media[row["media_index"]] if 0 <= row["media_index"] < len(media) else {}
        if not isinstance(item, dict) or item.get('ref') != row['ref'] or _media_metadata(item).get('sticker') != row['kind']:
            continue
        result.append({"candidate": row["candidate_id"], "fingerprint": row["asset_id"], "kind": row["kind"],
            "ref": row["ref"], "label": str(item.get("label") or "")[:80], "metadata": _media_metadata(item),
            "message_id": row["event_id"], "occurred_at": envelope.get("occurred_at"), "media_index": row["media_index"],
            "looked": bool(row["looked"])})
    return result


def _sticker_context(db, config, args, now):
    scope = _sticker_scope(config, args)
    if not scope:
        return None
    owner_group = _sticker_owner_group(config, args)
    shelf_scope = "owner" if scope == "owner" or owner_group else scope
    rows = db.execute(
        "SELECT name,note,sent FROM sticker_shelf WHERE shelf_owner=? "
        "UNION ALL SELECT name,note,sent FROM stickers WHERE scope=? "
        "AND NOT EXISTS (SELECT 1 FROM sticker_shelf WHERE shelf_owner=? AND (name=stickers.name OR asset_id=stickers.fingerprint)) "
        "ORDER BY name LIMIT ?",
        (shelf_scope, shelf_scope, shelf_scope, STICKER_SHELF),
    ).fetchall()
    candidates = _sticker_candidates(db, config, args, now)
    return {"shelf": [{"name": row["name"], "note": row["note"], "used": row["sent"]} for row in rows],
            "candidates": [{key: value for key, value in row.items() if key != "metadata"} for row in candidates[:4]],
            "note": "shelf 才是可按名字发送的已收藏表情包；candidates 只是本场景收到的候选。绘图参考图库不等于表情包收藏。"}


def _sticker_name(value, field="name"):
    value = " ".join(str(value or "").split())
    if not 1 <= len(value) <= 12 or any(char in value for char in "[]:"):
        raise ValueError("sticker %s must be 1-12 chars without []:" % field)
    return value


def _sticker_note(value):
    value = " ".join(str(value or "").split())
    if not 1 <= len(value) <= 80:
        raise ValueError("sticker note must be 1-80 chars")
    return value


def _sticker_cache(config, ref, metadata):
    cached = cached_media(config, ref)
    if cached:
        return cached
    fetched = read_media(config, {"op": "media", "kind": "image", "ref": ref})
    if not fetched.get("ok"):
        return None
    return cache_record(config, ref, "image", fetched)


def _saved_sticker(config, saved):
    try:
        root = Path(config["media_root"]) / "stickers" / "collected"
        path = Path(saved["path"])
        if path.parent != root or not root.is_absolute():
            return None
        info = assert_private(path, max_bytes=int(config.get("max_media_bytes", 20 * 1024 * 1024)))
        if info.st_size != saved["bytes"] or hashlib.sha256(path.read_bytes()).hexdigest() != saved["sha256"]:
            return None
        return saved
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _pin_sticker(config, cached):
    """A kept sticker owns a copy outside the expiring inbound cache."""
    root = Path(config["media_root"]) / "stickers" / "collected"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    assert_private(root, directory=True)
    source = Path(cached["path"])
    assert_private(source, max_bytes=int(config.get("max_media_bytes", 20 * 1024 * 1024)))
    if Path(config["media_root"]).resolve() not in source.resolve().parents:
        raise ValueError("STICKER_MEDIA_SCOPE")
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != cached.get("sha256"):
        raise ValueError("STICKER_MEDIA_INTEGRITY")
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(cached.get("media_type"))
    if not extension:
        raise ValueError("STICKER_MEDIA_TYPE")
    path = root / (digest + extension)
    saved = {"path": str(path), "sha256": digest, "bytes": len(data), "media_type": cached["media_type"]}
    if _saved_sticker(config, saved):
        return saved
    fd, temporary = tempfile.mkstemp(prefix=".sticker-", dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            private_fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(root)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return saved


def sticker_call(db, config, args, now):
    op = str(args.get("op") or "list")
    scope = _sticker_scope(config, args)
    if op in {"list", "pool"}:
        if not scope:
            raise ValueError("STICKER_SCENE_DENIED")
        context = _sticker_context(db, config, args, now) or {"shelf": [], "candidates": []}
        if op == "pool": return {"state": "listed", "candidates": context.get("candidates", [])}
        return {"state": "listed", **context}
    if not scope:
        raise ValueError("STICKER_SCENE_DENIED")
    owner_group = _sticker_owner_group(config, args)
    shelf_scope = "owner" if scope == "owner" or owner_group else scope
    if args.get("message_type") == "private" and scope != "owner":
        raise ValueError("STICKER_SCENE_DENIED")
    if op == "keep":
        name, note, candidate_id = _sticker_name(args.get("name")), _sticker_note(args.get("note") or args.get("when")), str(args.get("candidate") or args.get("fingerprint") or "")[:160]
        existing = db.execute("SELECT name FROM sticker_shelf WHERE asset_id=? AND shelf_owner=?", (candidate_id, shelf_scope)).fetchone()
        if not existing:
            asset_row = db.execute("SELECT asset_id FROM sticker_candidates WHERE candidate_id=? AND scope=? AND route=?",
                                   (candidate_id, scope, args.get("route_id"))).fetchone()
            if asset_row:
                existing = db.execute("SELECT name FROM sticker_shelf WHERE asset_id=? AND shelf_owner=?",
                                      (asset_row["asset_id"], shelf_scope)).fetchone()
        if existing:
            return {"state": "already_kept", "name": existing["name"]}
        if db.execute("SELECT COUNT(*) FROM sticker_shelf WHERE shelf_owner=?", (shelf_scope,)).fetchone()[0] >= STICKER_SHELF:
            raise ValueError("STICKER_SHELF_FULL")
        if db.execute("SELECT 1 FROM sticker_shelf WHERE shelf_owner=? AND name=?", (shelf_scope, name)).fetchone():
            raise ValueError("STICKER_NAME_TAKEN")
        row = next((row for row in _sticker_candidates(db, config, args, now) if row["candidate"] == candidate_id), None)
        if not row:
            raise ValueError("STICKER_CANDIDATE_GONE")
        if shelf_scope == "owner" and scope != "owner" and not owner_group:
            raise ValueError("STICKER_OWNER_SHELF_DENIED")
        if args.get("looked") is not True or not str(args.get("look_evidence") or "").strip():
            raise ValueError("STICKER_LOOK_EVIDENCE_REQUIRED")
        db.execute("UPDATE sticker_candidates SET looked=1,evidence=? WHERE candidate_id=? AND scope=? AND route=?",
                   (str(args["look_evidence"])[:300], row["candidate"], scope, args["route_id"]))
        metadata = {**row["metadata"], "source_route": args["route_id"], "source_event": row["message_id"], "media_index": row["media_index"]}
        if row["kind"] == "custom":
            cached = _sticker_cache(config, row["ref"], metadata)
            if not cached:
                raise ValueError("STICKER_NOT_REACHABLE")
            metadata["saved_media"] = _pin_sticker(config, cached)
            saved = metadata["saved_media"]
            db.execute("UPDATE sticker_assets SET sha256=?,media_type=?,byte_size=?,storage_path=?,metadata=? WHERE asset_id=?",
                       (saved["sha256"], saved["media_type"], saved["bytes"], saved["path"],
                        json.dumps(metadata, ensure_ascii=False), row["fingerprint"]))
        asset_id = row["fingerprint"]
        if row["kind"] == "market":
            required = ("emoji_id", "emoji_package_id", "key")
            if any(not isinstance(metadata.get(key), str) or not metadata[key] for key in required):
                raise ValueError("STICKER_MARKET_IDS_MISSING")
            db.execute("UPDATE sticker_assets SET metadata=? WHERE asset_id=?",
                       (json.dumps(metadata, ensure_ascii=False), row["fingerprint"]))
        # Market keys and saved media belong to the exact source selected by this scene.
        db.execute("INSERT INTO sticker_shelf(shelf_owner,name,asset_id,note,metadata,kept_at) VALUES(?,?,?,?,?,?)",
                   (shelf_scope, name, asset_id, note, json.dumps(metadata, ensure_ascii=False), now))
        # The legacy tables have global UNIQUE constraints and are retained only
        # as a best-effort compatibility projection.  New scope facts above
        # must never fail because an old scene used the same name.
        db.execute("INSERT OR IGNORE INTO stickers(name,fingerprint,kind,ref,label,metadata,note,kept_at,scope) VALUES(?,?,?,?,?,?,?,?,?)",
                   (name, asset_id, row["kind"], row["ref"], row["label"], json.dumps(metadata, ensure_ascii=False), note, now, shelf_scope))
        db.execute("INSERT OR IGNORE INTO sticker_memory(fingerprint,name,note,state,updated_at,scope) VALUES(?,?,?,?,?,?)",
                   (asset_id, name, note, "kept", now, shelf_scope))
        db.execute("UPDATE sticker_candidates SET state='kept' WHERE candidate_id=?", (row["candidate"],))
        return {"state": "kept", "name": name, "shelf_count": db.execute("SELECT COUNT(*) FROM sticker_shelf WHERE shelf_owner=?", (shelf_scope,)).fetchone()[0]}
    if op == "drop":
        if args.get("message_type") == "group" and not owner_group:
            shelf_scope = scope
        name = _sticker_name(args.get("name"))
        row = db.execute("SELECT asset_id FROM sticker_shelf WHERE shelf_owner=? AND name=?", (shelf_scope, name)).fetchone()
        if not row: raise ValueError("STICKER_NOT_ON_SHELF")
        db.execute("DELETE FROM sticker_shelf WHERE shelf_owner=? AND name=?", (shelf_scope, name))
        db.execute("DELETE FROM stickers WHERE fingerprint=? AND (scope=? OR (scope='public' AND ?='owner'))",
                   (row['asset_id'], shelf_scope, shelf_scope))
        db.execute("UPDATE sticker_memory SET state='dropped',updated_at=? WHERE fingerprint=? AND scope=?", (now, row["asset_id"], shelf_scope))
        return {"state": "dropped", "name": name}
    if op == "rename":
        if args.get("message_type") == "group" and not owner_group:
            shelf_scope = scope
        old, new = _sticker_name(args.get("name")), _sticker_name(args.get("new_name"), "new_name")
        if db.execute("SELECT 1 FROM sticker_shelf WHERE shelf_owner=? AND name=?", (shelf_scope, new)).fetchone(): raise ValueError("STICKER_NAME_TAKEN")
        row = db.execute("SELECT asset_id FROM sticker_shelf WHERE shelf_owner=? AND name=?", (shelf_scope, old)).fetchone()
        if not row: raise ValueError("STICKER_NOT_ON_SHELF")
        note = _sticker_note(args.get("note") or args.get("when") or "已整理")
        db.execute("UPDATE sticker_shelf SET name=?,note=? WHERE shelf_owner=? AND name=?", (new, note, shelf_scope, old))
        db.execute("UPDATE OR IGNORE stickers SET name=?,note=? WHERE fingerprint=? AND (scope=? OR (scope='public' AND ?='owner'))",
                   (new, note, row['asset_id'], shelf_scope, shelf_scope))
        db.execute("UPDATE sticker_memory SET name=?,note=?,updated_at=? WHERE fingerprint=? AND scope=?", (new, note, now, row["asset_id"], shelf_scope))
        return {"state": "renamed", "name": new}
    if op == "resolve":
        if args.get("message_type") == "group" and not owner_group:
            shelf_scope = scope
        name = _sticker_name(args.get("name"))
        row = db.execute(
            "SELECT s.asset_id,s.sent,s.last_sent_at,a.kind,COALESCE(NULLIF(s.metadata,'{}'),a.metadata) AS metadata,"
            "a.sha256,a.media_type,a.byte_size,a.storage_path "
            "FROM sticker_shelf s JOIN sticker_assets a ON a.asset_id=s.asset_id "
            "WHERE s.shelf_owner=? AND s.name=?", (shelf_scope, name),
        ).fetchone()
        if not row: return {"state": "missing"}
        metadata = json.loads(row["metadata"] or "{}")
        if row["kind"] == "market":
            result = {"state": "resolved", "kind": "market", "name": name, **{key: metadata[key] for key in ("emoji_id", "emoji_package_id", "key") if metadata.get(key)}}
        else:
            cached = _saved_sticker(config, metadata["saved_media"]) if "saved_media" in metadata else None
            if not cached and row["storage_path"]:
                cached = _saved_sticker(config, {"path": row["storage_path"], "sha256": row["sha256"],
                                                 "bytes": row["byte_size"], "media_type": row["media_type"]})
            if not cached and metadata.get("source_ref"):
                cached = _sticker_cache(config, metadata["source_ref"], metadata)
            if not cached: return {"state": "unavailable", "reason": "STICKER_NOT_REACHABLE"}
            if "saved_media" not in metadata:
                cached = _pin_sticker(config, cached)
                metadata["saved_media"] = cached
                db.execute("UPDATE sticker_assets SET metadata=?,sha256=?,media_type=?,byte_size=?,storage_path=? WHERE asset_id=?",
                           (json.dumps(metadata, ensure_ascii=False), cached["sha256"], cached.get("media_type", ""),
                            cached["bytes"], cached["path"], row["asset_id"]))
            result = {"state": "resolved", "kind": "custom", "name": name, "path": cached["path"], "media_type": cached.get("media_type"), "sha256": cached.get("sha256"), "bytes": cached.get("bytes")}
        return {**result, 'asset_id': row['asset_id']}
    if op == "mark_sent":
        if args.get("message_type") == "group" and not owner_group:
            shelf_scope = scope
        name = _sticker_name(args.get("name"))
        publication = args.get('publication_id')
        message_id = args.get('platform_message_id')
        asset = args.get('asset_id')
        if (not isinstance(publication, str) or not publication.strip() or not isinstance(asset, str) or not asset
                or type(message_id) not in (int, str) or not message_id or not str(message_id).strip()):
            raise ValueError('STICKER_RECEIPT_REQUIRED')
        # Recovery and the durable effect queue can both visit the same receipt.
        # Reserve and count inside a single SQLite transaction, scoped to the asset
        # resolved before delivery. A replacement with the same name gets no credit.
        claim = db.execute('''INSERT OR IGNORE INTO sticker_send_receipts
            SELECT ?,?,shelf_owner,asset_id,? FROM sticker_shelf
            WHERE name=? AND shelf_owner=? AND asset_id=?''',
            (publication, str(message_id), now, name, shelf_scope, asset))
        if not claim.rowcount:
            if db.execute('SELECT 1 FROM sticker_send_receipts WHERE publication_id=?', (publication,)).fetchone():
                return {'state': 'duplicate'}
            return {"state": "missing"}
        db.execute("UPDATE sticker_shelf SET sent=sent+1,last_sent_at=? WHERE name=? AND shelf_owner=?", (now, name, shelf_scope))
        db.execute("UPDATE stickers SET sent=sent+1,last_sent_at=? WHERE name=? AND scope=?", (now, name, shelf_scope))
        return {"state": "sent", "name": name}
    raise ValueError("unsupported sticker operation")


def _restore_private_recalls(db, account_id):
    """Recover prior OneBot notices only for the matching account, DM and sender."""
    return db.execute(
        "INSERT OR IGNORE INTO message_flags(route,event_id,flag,value,created_at) "
        "SELECT m.route,p.event_id,'recalled','1',p.created_at FROM platform_events p "
        "JOIN messages m ON m.route='qq-private-' || json_extract(p.payload,'$.user_id') "
        "AND json_extract(m.body,'$.event_id')=p.event_id "
        "WHERE p.event_type='friend_recall' AND p.account_id=? AND json_valid(p.payload) "
        "AND p.event_id=CAST(json_extract(p.payload,'$.message_id') AS TEXT) "
        "AND m.sender=CAST(json_extract(p.payload,'$.user_id') AS TEXT) "
        "AND json_extract(m.body,'$.occurred_at')<=p.created_at",
        (str(account_id),)).rowcount


def call(config, args):
    route, sender = args["route_id"], args["sender_id"]
    try:
        domain, domain_routes = native_cognition.resolve(config, route)
    except ValueError:
        # Deterministic maintenance/automation jobs use a session identity, not
        # a QQ scene.  Scene-bound actions still re-resolve and reject it.
        domain, domain_routes = route, [route]
    legacy_scopes = domain_routes if domain == native_cognition.OWNER else []
    # Peer grants are deployment-owned and private-only, not inferred from text.
    # The owner Web session is bound by the Host to an admitted owner session;
    # its route resolves into the same durable owner memory domain.
    privileged = (domain == native_cognition.OWNER or
                  (args.get("message_type") == "private"
                   and sender in config.get("memory_private_peers", [])))
    action = args.get("action", "recall")
    query = str(args.get("query", ""))[:200]
    if action in {"knowledge_search", "knowledge_read"}:
        from soyo.knowledge import call as knowledge_call
        return knowledge_call(config, args, authorized=privileged)
    with connect(config) as db:
        now = time.time()
        # A probe turn may build the same scene context (recent messages/media)
        # but must not write memory: it is a diagnostic read, not a real turn.
        readonly = bool(args.get("readonly"))
        if action == "prepare_context":
            inputs = args.get("inputs") or [args]
            if not isinstance(inputs, list) or len(inputs) > 32:
                raise ValueError("bounded current inputs required")
            for envelope in inputs:
                if (envelope.get("route_id") != route or envelope.get("sender_id") != sender or
                        envelope.get("message_type") != args.get("message_type")):
                    raise ValueError("current inputs cannot cross actors/scenes")
                if not readonly:
                    record_in(db, envelope, config)
                    if str(envelope.get("text") or "").strip():
                        db.execute("INSERT OR IGNORE INTO turns(route,session_id,role,sender,event_id,content,occurred_at,created_at) VALUES(?,?,'user',?,?,?,?,?)",
                            (route, route, sender, envelope["event_id"], envelope["text"], envelope["occurred_at"], now))
            # The boundary uses the latest admitted source, while the complete
            # batch is supplied separately to the native Agent without truncation.
            action = "context"
        elif action == "context":
            # The gateway has already durably admitted the source. Index the
            # user turn in the same SQLite transaction that builds its context;
            # this keeps the hot path single-write and makes read-your-writes
            # explicit without a second pre-host worker call.  A readonly probe
            # skips both writes and only reads the scene.
            if not readonly:
                record_in(db, args, config)
                if str(args.get("text") or "").strip():
                    db.execute(
                        "INSERT OR IGNORE INTO turns(route,session_id,role,sender,event_id,content,occurred_at,created_at) VALUES(?,?,'user',?,?,?,?,?)",
                        (route, str(args.get("session_id") or route), sender, args["event_id"],
                         str(args.get("text") or "")[:16000], float(args.get("occurred_at") or now), now),
                    )
        if action in native_cognition.ACTIONS:
            return native_cognition.call(db, config, args)
        if action == "sticker":
            return sticker_call(db, config, args, now)
        if action in {"legacy_inspect", "legacy_stage", "legacy_apply"}:
            if not privileged:
                raise ValueError("legacy memory operator grant required")
            if __package__:
                from . import native_legacy
            else:
                import native_legacy
            return native_legacy.call(db, config, args)
        if action == 'note_source_guard':
            if __package__:
                from .note_source_guard import check
            else:
                from note_source_guard import check
            return check(db, config, args, now)
        if action == "automation_context":
            hours = max(1.0, min(24.0, float(args.get("hours", 6) or 6)))
            rows = []
            for row in db.execute(
                "SELECT m.route,m.body FROM messages m WHERE m.route LIKE 'qq-group-%' AND m.historical=0 "
                "AND CAST(json_extract(m.body,'$.occurred_at') AS REAL)>=? "
                "AND NOT EXISTS (SELECT 1 FROM message_flags f WHERE f.route=m.route "
                "AND f.event_id=json_extract(m.body,'$.event_id') AND f.flag='recalled') ORDER BY m.seq DESC LIMIT 120",
                (now - hours * 3600,),
            ):
                value = json.loads(row["body"])
                if value.get("historical"):
                    continue
                rows.append({"route_id": row["route"], "sender_id": value.get("sender_id"),
                             "text": str(value.get("text") or "")[:1200], "occurred_at": value.get("occurred_at")})
            return {"state": "observed", "job_id": str(args.get("job_id") or ""), "rows": list(reversed(rows))}
        if action == "memory_maintenance":
            if config.get('cognition_enabled'):
                restored = _restore_private_recalls(db, config.get('account_id', ''))
                return {**native_cognition.maintain(db, now, config), 'private_recalls_restored': restored}
            hours = max(1.0, min(168.0, float(args.get("hours", 24) or 24)))
            cutoff = now - hours * 3600
            routes = [row[0] for row in db.execute(
                "SELECT DISTINCT route FROM messages WHERE route LIKE 'qq-group-%' "
                "AND CAST(json_extract(body,'$.occurred_at') AS REAL)>=? ORDER BY route", (cutoff,))]
            created, examined = 0, 0
            for target_route in routes:
                rows = db.execute(
                    "SELECT seq,body FROM messages WHERE route=? AND CAST(json_extract(body,'$.occurred_at') AS REAL)>=? "
                    "ORDER BY seq ASC LIMIT 200", (target_route, cutoff)).fetchall()
                if not rows:
                    continue
                examined += len(rows)
                source_seq = int(rows[-1]["seq"])
                previous = db.execute(
                    "SELECT 1 FROM summaries WHERE route=? AND source_seq>=? LIMIT 1",
                    (target_route, source_seq),
                ).fetchone()
                if previous:
                    continue
                values = [json.loads(row["body"]) for row in rows]
                participants = sorted({str(value.get("sender_id") or "") for value in values if value.get("sender_id")})[:32]
                snippets = [str(value.get("text") or "").strip().replace("\n", " ")[:180] for value in values[-12:]]
                snippets = [item for item in snippets if item]
                summary = f"公开群聊整理：{len(rows)} 条消息；最近内容：" + " / ".join(snippets)
                db.execute(
                    "INSERT INTO summaries(route,source_seq,summary,participants,created_at) VALUES(?,?,?,?,?)",
                    (target_route, source_seq, summary[:12000], json.dumps(participants, ensure_ascii=False), now),
                )
                created += 1
            return {"state": "completed", "kind": "memory_maintenance", "hours": hours,
                    "routes_examined": len(routes), "messages_examined": examined,
                    "summaries_created": created, "semantic_promotion": False,
                    "note": "确定性公开场景整理；未读取旧 Hermes memory，未进行模型语义晋升或外部发布。"}
        if action == "platform_event":
            raw = args.get("event") if isinstance(args.get("event"), dict) else {}
            clean = {key: value for key, value in raw.items() if key not in {"access_token", "token", "cookies", "secret"}}
            event_type = str(raw.get("request_type") or raw.get("notice_type") or raw.get("post_type") or "unknown")[:80]
            event_id = str(raw.get("request_id") or raw.get("message_id") or raw.get("time") or "")[:160]
            target = str(raw.get("group_id") or raw.get("user_id") or "")
            db.execute("INSERT OR IGNORE INTO platform_events(account_id,route,event_id,event_type,status,payload,created_at) VALUES(?,?,?,?,?,?,?)",
                       (str(config.get("account_id") or ""), "qq-" + event_type + "-" + target if target else "", event_id, event_type, "observed", json.dumps(clean, ensure_ascii=False)[:30000], now))
            recall_route = None
            if raw.get("notice_type") == "group_recall" and raw.get("group_id"):
                recall_route = "qq-group-" + str(raw["group_id"])
            elif raw.get("notice_type") == "friend_recall" and raw.get("user_id"):
                recall_route = "qq-private-" + str(raw["user_id"])
            if (recall_route and native_cognition.QQ_ROUTE.fullmatch(recall_route)
                    and raw.get("message_id") is not None and str(raw['message_id']).strip()):
                db.execute("INSERT OR IGNORE INTO message_flags(route,event_id,flag,value,created_at) VALUES(?,?,?,?,?)",
                           (recall_route, str(raw["message_id"]), "recalled", "1", now))
            return {"state": "platform_event_recorded", "event_type": event_type}
        if action == 'image_sources':
            message_id = str(args.get('message_id') or '')[:160]
            if not message_id and not query.strip():
                raise ValueError('An explicit image source message or query is required')
            return {'state': 'observed', 'sources': native_recall.media_sources(
                db, domain_routes, message_id=message_id, query=query)}
        if action == "attach_forward":
            event_id = str(args.get("event_id") or "")[:160]
            value = args.get("forward_context") if isinstance(args.get("forward_context"), dict) else {}
            row = db.execute(
                "SELECT seq,body FROM messages WHERE route=? AND json_extract(body,'$.event_id')=? ORDER BY seq DESC LIMIT 1",
                (route, event_id),
            ).fetchone()
            if not row:
                return {"state": "forward_not_attached", "reason": "message_not_found", "event_id": event_id}
            body = json.loads(row["body"]); body["forward_context"] = value
            db.execute("UPDATE messages SET body=? WHERE seq=?", (json.dumps(body, ensure_ascii=False), row["seq"]))
            return {"state": "forward_attached", "event_id": event_id}
        if action == "automation_watchdog":
            try:
                from native_tools import call as native_action
                login = native_action(config, {"action": "get_status", "params": {}, "sender_id": sender, "route_id": route})
            except Exception as error:
                login = {"success": False, "error": type(error).__name__}
            status_file = Path(str(config.get("status_file") or ""))
            status = json.loads(status_file.read_text(encoding='utf-8')) if status_file.is_file() else {}
            socket_ok = Path(str(config.get("host_socket") or "")).exists() and status.get("state") == "connected" and now - float(status.get("updated_at") or 0) < 30
            alert = ""
            if not login.get("success") or not socket_ok or (login.get("data") or {}).get("online") is False:
                alert = "⚠️ Bot transport watchdog: OneBot/native host health is not fully ready。"
            old = db.execute("SELECT value FROM self_state WHERE key='transport-watchdog'").fetchone()
            state = json.loads(old[0]) if old else {}
            unhealthy = bool(alert)
            unhealthy_count = int(state.get("unhealthy_count") or 0) + 1 if unhealthy else 0
            # A schedule can run during the short DSH/OneBot reconnect window.
            # Do not publish a private alarm for one transient observation;
            # require two consecutive unhealthy checks before notifying owner.
            if alert and unhealthy_count < 2:
                alert = ""
            if alert and now - float(state.get("last_alert") or 0) < 300:
                alert = ""
            db.execute("INSERT INTO self_state(key,value,source,updated_at) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                       ("transport-watchdog", json.dumps({"last_alert": now if alert else state.get("last_alert", 0),
                           "healthy": not unhealthy, "unhealthy_count": unhealthy_count}), "native-watchdog", now))
            return {"state": "observed", "login": login, "native_socket": socket_ok, "alert": alert}
        if action == "social_event":
            row = db.execute("SELECT * FROM scene_state WHERE route=?", (route,)).fetchone()
            values = dict(row) if row else {"route": route, "attentive": 0, "silent_count": 0,
                                             "episode_phase": "empty", "turn_count": 0, "decision_epoch": 0}
            if bool(args.get("mentioned")) and not bool(args.get("historical")):
                values.update(attentive=1, silent_count=0,
                              episode_phase="starting" if values.get("episode_phase") in {"empty", "exiting", "winding_down"} else "mid")
            db.execute("INSERT INTO scene_state(route,attentive,silent_count,episode_phase,turn_count,decision_epoch,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(route) DO UPDATE SET attentive=excluded.attentive,silent_count=excluded.silent_count,episode_phase=excluded.episode_phase,updated_at=excluded.updated_at",
                       (route, int(values.get("attentive", 0)), int(values.get("silent_count", 0)), values.get("episode_phase", "empty"),
                        int(values.get("turn_count", 0)), int(values.get("decision_epoch", 0)), now))
            return {"state": "social_event_recorded", "route_id": route}
        if action == "social_reply":
            db.execute("INSERT INTO scene_state(route,attentive,silent_count,episode_phase,turn_count,decision_epoch,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(route) DO UPDATE SET attentive=1,silent_count=0,episode_phase='mid',turn_count=scene_state.turn_count+1,updated_at=excluded.updated_at",
                       (route, 1, 0, "mid", 1, 0, now))
            return {"state": "social_reply_recorded", "route_id": route}
        if action == "attach_receipt":
            publication_id = str(args.get("publication_id") or "")[:200]
            platform_message_id = str(args.get("platform_message_id") or "")[:160]
            if not publication_id or not platform_message_id:
                raise ValueError("receipt identity required")
            updated = db.execute(
                "UPDATE turns SET platform_message_id=? WHERE route=? AND role='assistant' AND event_id=?",
                (platform_message_id, route, publication_id),
            ).rowcount
            turn = db.execute(
                "SELECT content,occurred_at,sender FROM turns WHERE route=? AND role='assistant' AND event_id=? LIMIT 1",
                (route, publication_id),
            ).fetchone()
            if turn:
                db.execute(
                    "INSERT OR REPLACE INTO outbound_messages(route,publication_id,platform_message_id,sender,content,occurred_at,created_at) VALUES(?,?,?,?,?,?,?)",
                    (route, publication_id, platform_message_id, turn["sender"], turn["content"], turn["occurred_at"], now),
                )
            return {"state": "receipt_attached", "route_id": route,
                    "publication_id": publication_id, "platform_message_id": platform_message_id,
                    "updated": bool(updated)}
        if action == "record_outbound":
            publication_id = str(args.get("publication_id") or "")[:200]
            platform_message_id = str(args.get("platform_message_id") or "")[:160]
            content = str(args.get("content") or "")[:16000]
            if not publication_id or not platform_message_id or not content:
                raise ValueError("outbound receipt identity/content required")
            db.execute(
                "INSERT OR REPLACE INTO outbound_messages(route,publication_id,platform_message_id,sender,content,occurred_at,created_at) VALUES(?,?,?,?,?,?,?)",
                (route, publication_id, platform_message_id, str(args.get("sender_id") or config.get("account_id") or "")[:80],
                 content, float(args.get("occurred_at") or now), now),
            )
            return {"state": "outbound_recorded", "route_id": route,
                    "publication_id": publication_id, "platform_message_id": platform_message_id}
        if action == "remember":
            key, value = str(args.get("key", ""))[:160], str(args.get("value", ""))[:2000]
            if not key.strip() or not value.strip():
                raise ValueError("key and value required")
            scope = "global" if privileged and args.get("shared") is True else domain
            db.execute("INSERT INTO fact_revisions(scope,key,value,source,source_event,reason,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                       (scope, key, value, sender, str(args.get("event_id") or "")[:200],
                        str(args.get("reason") or "")[:500], now,
                        now + min(365 * 86400, max(0, float(args.get("ttl_seconds") or 0))) if args.get("ttl_seconds") else 0))
            db.execute("INSERT INTO facts VALUES(?,?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value,source=excluded.source",
                       (scope, key, value, sender))
            return {"state": "stored", "scope": "shared" if scope == "global" else ("owner" if domain == native_cognition.OWNER else "scene")}
        if action == "person":
            if args.get("message_type") != "private" or not privileged:
                raise ValueError("person understanding requires an authorized private owner scene")
            person_id = str(args.get("person_id") or sender)[:80]
            understanding = str(args.get("understanding") or "")[:4000]
            if not understanding.strip(): raise ValueError("person understanding required")
            db.execute("INSERT INTO people(person_id,scope,display_name,understanding,trust,source,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(person_id) DO UPDATE SET display_name=excluded.display_name,understanding=excluded.understanding,trust=excluded.trust,source=excluded.source,updated_at=excluded.updated_at",
                       (person_id, domain, str(args.get("display_name") or person_id)[:160], understanding,
                        max(0.0, min(1.0, float(args.get("trust", 0.5)))), sender, now))
            return {"state": "person_recorded", "person_id": person_id}
        if action == "feel":
            if not privileged:
                raise ValueError("private feeling update requires owner grant")
            mood = str(args.get("mood") or "").strip()[:80]; reason = str(args.get("reason") or "")[:1000]
            intensity = max(0.0, min(1.0, float(args.get("intensity", 0.5))))
            if not mood: raise ValueError("mood required")
            db.execute("INSERT INTO emotions(scope,mood,intensity,reason,lingering,source,created_at) VALUES(?,?,?,?,?,?,?)",
                       ("global" if args.get("shared") is True else domain, mood, intensity, reason,
                        int(bool(args.get("lingering"))), sender, now))
            return {"state": "emotion_recorded", "mood": mood, "intensity": intensity}
        if action == "record_owner_message":
            if domain != native_cognition.OWNER or not route.startswith("dsh-owner:"):
                raise ValueError("owner Web memory route required")
            text = str(args.get("text") or "")[:16000]
            event_id = str(args.get("event_id") or "")[:200]
            occurred_at = float(args.get("occurred_at") or now)
            if not text.strip() or not event_id:
                raise ValueError("owner Web message identity/content required")
            identity = hashlib.sha256(json.dumps([route, event_id, int(occurred_at)], separators=(",", ":")).encode()).hexdigest()
            envelope = {"route_id": route, "event_id": event_id, "sender_id": sender or "owner",
                        "message_type": "private", "target_id": sender or "owner", "text": text,
                        "occurred_at": occurred_at, "source": "owner-web", "historical": False}
            db.execute("INSERT OR IGNORE INTO messages(route,event,sender,body,text,historical) VALUES(?,?,?,?,?,?)",
                       (route, identity, sender or "owner", json.dumps(envelope, ensure_ascii=False),
                        text, 0))
            return {"state": "owner_message_recorded", "route_id": route, "domain": domain,
                    "duplicate": db.execute("SELECT changes()").fetchone()[0] == 0}
        if action in {"record_turn", "record_assistant"}:
            role = str(args.get("role") or ("assistant" if action == "record_assistant" else "user"))[:32]
            content = str(args.get("content") or "")[:16000]
            event_id = str(args.get("event_id") or "")[:200]
            if not content.strip():
                raise ValueError("turn content required")
            db.execute("INSERT OR IGNORE INTO turns(route,session_id,role,sender,event_id,content,platform_message_id,occurred_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (route, str(args.get("session_id") or "")[:160], role, sender,
                         event_id, content, str(args.get("platform_message_id") or "")[:160],
                         float(args.get("occurred_at") or now), now))
            return {"state": "turn_recorded", "route_id": route, "role": role}
        if action == "record_summary":
            summary = str(args.get("summary") or "")[:12000]
            if not summary.strip():
                raise ValueError("summary required")
            source_seq = int(args.get("source_seq") or 0)
            source_seqs = args.get("source_seqs")
            if source_seqs is None:
                source_seqs = [source_seq] if source_seq else []
            if not isinstance(source_seqs, list) or len(source_seqs) > 48 or any(type(seq) is not int or seq < 1 for seq in source_seqs):
                raise ValueError("bounded summary sources required")
            if source_seqs:
                native_cognition.source_rows(db, domain_routes, sorted(set(source_seqs)))
                source_seq = max(source_seqs) if source_seqs else 0
            db.execute("INSERT INTO summaries(route,source_seq,summary,participants,created_at,source_seqs) VALUES(?,?,?,?,?,?)",
                       (domain, source_seq, summary,
                        json.dumps(args.get("participants") or [], ensure_ascii=False), now,
                        json.dumps(sorted(set(source_seqs)))))
            return {"state": "summary_recorded", "route_id": domain, "source_bound": bool(source_seqs)}
        if action == "self_state":
            if not privileged:
                raise ValueError("self state changes require an owner-private grant")
            key = str(args.get("key") or "").strip()[:120]
            value = str(args.get("value") or "")[:4000]
            if not key or not value:
                raise ValueError("self state key/value required")
            db.execute("INSERT INTO self_state(key,value,source,updated_at,scope) VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,source=excluded.source,updated_at=excluded.updated_at,scope=excluded.scope",
                       (key, value, sender or "native", now, "public" if args.get("shared") is True else ("owner" if domain == native_cognition.OWNER else domain)))
            return {"state": "self_state_recorded", "key": key}
        if action == "commitment":
            return native_goals.call(db, config, args, privileged)
        if action == "note":
            kind = str(args.get("kind") or "reflection").strip()[:40]
            content = str(args.get("content") or "")[:6000]
            scope = "global" if privileged and args.get("shared") is True else domain
            if not content.strip():
                raise ValueError("note content required")
            db.execute("INSERT INTO notes(scope,kind,content,source,created_at) VALUES(?,?,?,?,?)",
                       (scope, kind, content, sender, now))
            return {"state": "note_recorded", "scope": scope, "kind": kind}
        if action == "action_report":
            action_id = str(args.get("id") or "").strip()[:160]
            status = str(args.get("status") or "").strip()[:32]
            if not action_id or status not in {"queued", "running", "completed", "failed", "unknown", "cancelled"}:
                raise ValueError("bounded action report required")
            db.execute("INSERT INTO action_reports(id,route,kind,status,goal,report,evidence,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,report=excluded.report,evidence=excluded.evidence,updated_at=excluded.updated_at",
                       (action_id, route, str(args.get("kind") or "action")[:40], status,
                        str(args.get("goal") or "")[:2000], str(args.get("report") or "")[:12000],
                        json.dumps(args.get("evidence") or [], ensure_ascii=False), now, now))
            return {"state": "action_recorded", "id": action_id, "status": status}
        fact_scopes = list(dict.fromkeys([domain, "global", *legacy_scopes]))
        fact_marks = ",".join("?" for _ in fact_scopes)
        fact_rows = db.execute(
            "SELECT f.scope,f.key,f.value,f.source FROM facts f WHERE scope IN (" + fact_marks + ") AND (f.key LIKE ? OR f.value LIKE ?) "
            "AND " + native_recall.VISIBLE_FACT + " ORDER BY (scope=?) DESC,f.key LIMIT 64",
            (*fact_scopes, "%" + query + "%", "%" + query + "%", now, domain))
        facts, seen_facts = [], set()
        for row in fact_rows:
            if row["key"] in seen_facts:
                continue
            seen_facts.add(row["key"])
            facts.append(dict(row))
            if len(facts) >= 12:
                break
        # Legacy Hermes is an explicit recall source, never ambient QQ
        # context. The old implementation treated an empty context query as
        # LIKE '%%' and injected unrelated private/group history into every
        # owner DM turn.
        legacy = []
        old = Path(config.get("legacy_memory_db", ""))
        if action == "recall" and not query.strip():
            raise ValueError("legacy recall requires an explicit query")
        if action == "recall" and privileged and old.is_file():
            with sqlite3.connect(old.resolve().as_uri() + "?mode=ro", uri=True) as source:
                source.execute("PRAGMA query_only=ON")
                legacy = [{"key": row[0], "value": row[1], "origin": "legacy_read_only"}
                          for row in source.execute(
                              "SELECT key,value FROM long_term_entries WHERE active=1 AND (key LIKE ? OR value LIKE ?) ORDER BY updated_at DESC LIMIT 12",
                              ("%" + query + "%", "%" + query + "%"))]
        turn_scopes = list(dict.fromkeys([domain, *legacy_scopes]))
        turns = []
        if action in {"context", "recall"}:
            turns = [dict(row) for row in db.execute(
                "SELECT role,sender,event_id,content,occurred_at FROM turns t WHERE route IN (" +
                ",".join("?" for _ in turn_scopes) + ") AND (content LIKE ? OR ?='') "
                "AND NOT EXISTS (SELECT 1 FROM message_flags f WHERE f.route=t.route "
                "AND f.event_id=t.platform_message_id AND f.flag='recalled') "
                "ORDER BY occurred_at DESC,id DESC LIMIT 20",
                (*turn_scopes, "%" + query + "%", query if action == "recall" else ""))]
            turns.reverse()
            for item in turns:
                if db.execute("SELECT 1 FROM message_flags WHERE route IN (" +
                              ",".join("?" for _ in domain_routes) + ") AND event_id=? AND flag='recalled'",
                              (*domain_routes, item["event_id"])).fetchone():
                    item["content"] = "[该来源已撤回]"; item["recalled"] = True
        result = {"state": "observed", "domain": domain, "facts": facts, "legacy": legacy, "turns": turns}
        if action in {"context", "recall"}:
            result["cognition"] = native_cognition.context(
                db, route, query if action == "recall" else "", now, config=config, readonly=readonly)
        if action == "context":
            result['speak_from_program'] = {'one_self': '你保持私有人格文件中的同一身份，同时在不同会话生活；你在这里说过的话就是你自己说的。这里不带其他场景的聊天或权限。'}
            # Only enum/intensity from public native Soyo expressions may linger
            # across scenes. All source text/person records stay in their scene.
            result['lingering_self_affect'] = native_cognition.native_reflection.shared_affect(db, now)
            # Only the admitted @/DM asks for a context build. Ambient events just INSERT.
            boundary = db.execute("SELECT seq FROM messages WHERE route IN (" +
                                   ",".join("?" for _ in domain_routes) + ") AND json_extract(body,'$.event_id')=? "
                                   "AND CAST(json_extract(body,'$.occurred_at') AS INTEGER)=? ORDER BY seq DESC LIMIT 1",
                                   (*domain_routes, args["event_id"], int(args["occurred_at"]))).fetchone()
            if boundary is None:
                # A readonly probe has not admitted its own event yet, so it is
                # absent from the corpus.  Fall back to the current tail of the
                # scene so recent messages and their media are still visible;
                # the caller excludes the probe event by event_id regardless.
                boundary = db.execute("SELECT COALESCE(MAX(seq),0) FROM messages WHERE route IN (" +
                                       ",".join("?" for _ in domain_routes) + ")", domain_routes).fetchone()
            recent_limit = max(10, min(200, int(config.get("qq_recent_message_limit", 60))))
            rows = db.execute("SELECT route,body FROM messages WHERE route IN (" +
                              ",".join("?" for _ in domain_routes) + ") AND seq<=? ORDER BY seq DESC LIMIT ?",
                              (*domain_routes, boundary[0] if boundary else 0, recent_limit)).fetchall()
            result["recent"] = [{key: value for key, value in json.loads(row["body"]).items()
                                 if key in {"route_id", "event_id", "sender_id", "text", "occurred_at", "media", "reply_to", "forward_context"}}
                                 for row in reversed(rows)]
            for item in result["recent"]:
                if db.execute("SELECT 1 FROM message_flags WHERE route=? AND event_id=? AND flag='recalled'",
                              (item.get("route_id") or route, item["event_id"])).fetchone():
                    item["text"] = "[该来源已撤回]"; item["media"] = []; item.pop("forward_context", None); item["recalled"] = True
                else:
                    item["text"] = str(item.get("text") or "")[:2400]
            for item in result["facts"] + result["legacy"]:
                item["value"] = str(item["value"])[:800]
            summaries = []
            for row in db.execute(
                    "SELECT summary,participants,created_at,source_seq,source_seqs FROM summaries "
                    "WHERE route=? AND source_seq>0 ORDER BY id DESC LIMIT 8", (domain,)):
                refs = json.loads(row["source_seqs"]) if row["source_seqs"] else [row["source_seq"]]
                try:
                    native_cognition.source_rows(db, domain_routes, refs)
                except ValueError:
                    continue
                summaries.append({"summary": row["summary"], "participants": json.loads(row["participants"]),
                                  "created_at": row["created_at"], "source_seqs": refs})
                if len(summaries) >= 4:
                    break
            result["summaries"] = summaries
            state_scopes = list(dict.fromkeys(["public", domain, *legacy_scopes]))
            state_rows = db.execute(
                "SELECT scope,key,value,updated_at FROM self_state WHERE scope IN (" +
                ",".join("?" for _ in state_scopes) + ") ORDER BY updated_at DESC LIMIT 24", state_scopes).fetchall()
            self_state, seen_state = [], set()
            for row in state_rows:
                if row["key"] in seen_state:
                    continue
                seen_state.add(row["key"]); self_state.append({"key": row["key"], "value": row["value"], "updated_at": row["updated_at"]})
                if len(self_state) >= 12: break
            result["self_state"] = self_state
            goal_scopes = list(dict.fromkeys([domain, *legacy_scopes]))
            result["commitments"] = [dict(row) for row in db.execute(
                "SELECT id,title,status,due_at,revision FROM commitments WHERE route IN (" +
                ",".join("?" for _ in goal_scopes) + ") AND status IN ('open','blocked','snoozed') ORDER BY id DESC LIMIT 12", goal_scopes)]
            person_scopes = list(dict.fromkeys([domain, "global", *legacy_scopes]))
            people_rows = db.execute(
                "SELECT person_id,display_name,understanding,trust,updated_at FROM people WHERE scope IN (" +
                ",".join("?" for _ in person_scopes) + ") ORDER BY updated_at DESC LIMIT 24", person_scopes).fetchall()
            people, seen_people = [], set()
            for row in people_rows:
                if row["person_id"] in seen_people: continue
                seen_people.add(row["person_id"]); people.append(dict(row))
                if len(people) >= 12: break
            result["people"] = people
            current_person = db.execute(
                "SELECT person_id,understanding,trust,updated_at FROM people "
                "WHERE person_id=? AND scope='person'", (sender,)).fetchone()
            if current_person:
                profile = dict(current_person)
                # The denormalized profile has no source or visibility of its
                # own. Only expose its text when a current fact supports it.
                profiles = db.execute(
                    "SELECT kind,visibility,sources FROM cognition WHERE scope=? AND body=? "
                    "AND status IN ('candidate','promoted') AND (expires_at=0 OR expires_at>?)",
                    ("person:" + sender, profile['understanding'], now))
                if not any(native_cognition.person_sources(db, domain_routes, row, sender) for row in profiles):
                    profile['understanding'] = ''
                profile['display_name'] = ''
                result["people"] = [profile] + [
                    row for row in result["people"] if row.get("person_id") != sender]
            result["emotions"] = [dict(row) for row in db.execute(
                "SELECT mood,intensity,reason,lingering,created_at FROM emotions WHERE scope IN (" +
                ",".join("?" for _ in person_scopes) + ") ORDER BY id DESC LIMIT 8", person_scopes)]
            # Outbound native replies are kept in turns, not in the inbound
            # message table.  Surface them explicitly so the role brain can
            # see what it previously generated in this scene instead of
            # claiming that its own messages are invisible.  This is bounded
            # context only; delivery still requires a separate platform
            # receipt and is never inferred here.
            assistant_rows = db.execute(
                "SELECT sender,event_id,content,occurred_at,platform_message_id FROM turns t "
                "WHERE route IN (" + ",".join("?" for _ in turn_scopes) + ") AND role='assistant' "
                "AND NOT EXISTS (SELECT 1 FROM message_flags f WHERE f.route=t.route AND f.flag='recalled' "
                "AND f.event_id IN (t.event_id,t.platform_message_id)) "
                "ORDER BY occurred_at DESC,id DESC LIMIT 12",
                turn_scopes,
            ).fetchall()
            result["assistant_recent"] = [
                {"role": "assistant", "sender": row["sender"], "event_id": row["event_id"],
                  "content": str(row["content"])[:4000], "occurred_at": row["occurred_at"]}
                for row in reversed(assistant_rows)
            ]
            reply_id = str(args.get("reply_to") or "")[:160]
            if reply_id and db.execute(
                    "SELECT 1 FROM message_flags WHERE route IN (" + ','.join('?' for _ in domain_routes) +
                    ") AND event_id=? AND flag='recalled'", (*domain_routes, reply_id)).fetchone():
                result['reply_context'] = {'state': 'recalled', 'message_id': reply_id}
            elif reply_id:
                message = db.execute(
                    "SELECT route,body FROM messages WHERE route IN (" +
                    ",".join("?" for _ in domain_routes) + ") AND json_extract(body,'$.event_id')=? "
                    "ORDER BY seq DESC LIMIT 1", (*domain_routes, reply_id)).fetchone()
                if message:
                    value = json.loads(message["body"])
                    result["reply_context"] = {"state": "resolved", "kind": "inbound",
                        "message_id": reply_id, "sender_id": value.get("sender_id"),
                        "text": str(value.get("text") or "")[:8000],
                        "occurred_at": value.get("occurred_at"), "media": value.get("media") or []}
                else:
                    turn = db.execute(
                        "SELECT role,sender,event_id,platform_message_id,content,occurred_at FROM turns "
                        "WHERE route IN (" + ",".join("?" for _ in turn_scopes) + ") AND (platform_message_id=? OR event_id=?) "
                        "ORDER BY id DESC LIMIT 1", (*turn_scopes, reply_id, reply_id)).fetchone()
                    if turn:
                        result["reply_context"] = {"state": "resolved", "kind": turn["role"],
                            "message_id": reply_id, "sender_id": turn["sender"],
                            "publication_id": turn["event_id"],
                            "text": str(turn["content"] or "")[:8000],
                            "occurred_at": turn["occurred_at"]}
                    else:
                        outbound = db.execute(
                            "SELECT publication_id,platform_message_id,sender,content,occurred_at FROM outbound_messages "
                            "WHERE route IN (" + ",".join("?" for _ in domain_routes) +
                            ") AND platform_message_id=? ORDER BY id DESC LIMIT 1", (*domain_routes, reply_id)).fetchone()
                        if outbound:
                            result["reply_context"] = {"state": "resolved", "kind": "assistant",
                                "message_id": reply_id, "sender_id": outbound["sender"],
                                "publication_id": outbound["publication_id"],
                                "text": str(outbound["content"] or "")[:8000],
                                "occurred_at": outbound["occurred_at"]}
                        else:
                            result["reply_context"] = {"state": "unavailable", "message_id": reply_id}
            else:
                result["reply_context"] = {"state": "not_requested"}
            result["scene_state"] = dict(db.execute("SELECT attentive,silent_count,episode_phase,turn_count,decision_epoch,updated_at FROM scene_state WHERE route=?", (route,)).fetchone() or {})
            # The legacy-shaped fields above remain for existing data/UI
            # consumers.  The QQ Host prompt uses this single bounded surface
            # so source classes cannot independently grow the prompt.  The
            # current user text is candidate-recall input only; the model still
            # decides whether any candidate is relevant or should be spoken.
            context_query = str(args["query"] if "query" in args else args.get("text") or "")[:240]
            current_event = str(args.get("event_id") or "")
            surface_recent = [item for item in result.get("recent", [])
                              if str(item.get("event_id") or "") != current_event
                              and not item.get("recalled")]
            recall = native_recall.collect(
                db, config, route, context_query, now,
                excluded_events={current_event},
                person_id=sender,
                mark_elsewhere=not readonly,
            )
            result['recalled_media'] = native_recall.media_sources(db, domain_routes,
                source_seqs=[seq for item in recall['candidates'] if item.get('media_sources')
                             for seq in item.get('source_seqs', [])])
            result["memory_surface"] = native_recall.build_surface(
                recall,
                recent=surface_recent,
                assistant_recent=result.get("assistant_recent"),
                reply_context=result.get("reply_context"),
                commitments=result.get("commitments"),
                self_state=result.get("self_state"),
                people=result.get("people"),
                emotions=result.get("emotions"),
                scene_state=result.get("scene_state"),
            )
            sticker_context = _sticker_context(db, config, args, now)
            if sticker_context:
                result["stickers_from_program"] = sticker_context
                result["memory_surface"]["stickers_from_program"] = sticker_context
            # Legacy remains an explicit operator source in recall; it is never
            # silently injected into the resident scene context.
            result["legacy"] = []
        return result


if __name__ == "__main__":
    from soyo.platform import load_private_json
    config = load_private_json(Path(sys.argv[1]))
    if "--stream" in sys.argv[2:]:
        for line in sys.stdin.buffer:
            request = {}
            try:
                if len(line) > 2 * 1024 * 1024:
                    raise ValueError("bounded worker request required")
                request = json.loads(line)
                result = {"id": request["id"], "result": call(config, request["args"])}
            except Exception as error:
                result = {"id": request.get("id"), "error": type(error).__name__}
            print(json.dumps(result, ensure_ascii=False), flush=True)
    else:
        arguments = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024))
        print(json.dumps(call(config, arguments), ensure_ascii=False))
