"""Rolling settlement, owner domain and explicit legacy import contracts."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from soyo.qq import native_cognition, native_memory


def setup(tmp_path):
    return {
        "corpus_db": str(tmp_path / "corpus.db"),
        "native_root": str(tmp_path),
        "legacy_memory_db": str(tmp_path / "old.db"),
        "memory_private_peers": ["100001"],
        "admin_ids": ["100001"],
        "owner_sessions": ["soyo-owner"],
        "cognition_enabled": True,
        "cognition_min_sources": 2,
        "cognition_roll_seconds": 3600,
        "cognition_idle_seconds": 7200,
    }


def message(config, route, event, text, stamp=100, sender="100002", message_type="group"):
    envelope = {"route_id": route, "event_id": event, "sender_id": sender,
                "message_type": message_type, "target_id": route.rsplit("-", 1)[-1],
                "text": text, "occurred_at": stamp}
    native_memory.record(config, envelope)
    with sqlite3.connect(config["corpus_db"]) as db:
        return db.execute("SELECT seq FROM messages WHERE route=? AND json_extract(body,'$.event_id')=? ORDER BY seq DESC LIMIT 1",
                          (route, event)).fetchone()[0]


def call(config, route, action, **extra):
    message_type = "private" if route.startswith("qq-private-") else "group"
    sender = route.rsplit("-", 1)[-1] if message_type == "private" else "100002"
    return native_memory.call(config, {"action": action, "route_id": route, "sender_id": sender,
                                       "message_type": message_type, **extra})


def test_owner_private_and_web_share_domain_while_groups_stay_isolated(tmp_path):
    config = setup(tmp_path)
    owner = "qq-private-100001"
    web = "dsh-owner:soyo-owner"
    first = message(config, owner, "owner-1", "主人喜欢安静的晚上", stamp=100, sender="100001", message_type="private")
    second = message(config, web, "web-1", "主人今天在 Web 里说想听爵士", stamp=101, sender="100001", message_type="private")
    prepared = call(config, owner, "cognition_prepare", force=True)
    assert prepared["state"] == "prepared"
    assert {row["route"] for row in prepared["sources"]} == {owner, web}
    assert {row["seq"] for row in prepared["sources"]} == {first, second}
    result = call(config, owner, "cognition_apply", batch_id=prepared["batch_id"],
                  source_model="fixture",
                  payload=json.dumps({"entries": [{"kind": "fact", "key": "music",
                      "body": "主人喜欢安静的晚上和爵士", "sources": [first, second],
                      "confidence": .9, "salience": .8}]}, ensure_ascii=False))
    assert result["state"] == "applied"
    assert call(config, web, "cognition_read")["memories"][0]["key"] == "music"
    assert call(config, "qq-group-999999", "cognition_read")["memories"] == []
    # A fact written through the owner Web route is visible in the owner DM.
    call(config, web, "remember", key="late", value="主人喜欢深夜工作")
    assert any(row["key"] == "late" for row in call(config, owner, "recall", query="深夜")["facts"])


def test_failed_batch_retries_the_same_sources_and_does_not_skip_watermark(tmp_path):
    config = setup(tmp_path)
    route = "qq-group-123456"
    first = message(config, route, "a", "第一句话", stamp=100)
    second = message(config, route, "b", "第二句话", stamp=101)
    prepared = call(config, route, "cognition_prepare", force=True)
    assert prepared["state"] == "prepared"
    batch_id = prepared["batch_id"]
    call(config, route, "cognition_failed", batch_id=batch_id, reason="fixture-failure")
    retry = call(config, route, "cognition_prepare", force=True)
    assert retry["state"] == "prepared" and retry["batch_id"] == batch_id
    assert {row["seq"] for row in retry["sources"]} == {first, second}
    call(config, route, "cognition_apply", batch_id=batch_id, source_model="fixture",
         payload=json.dumps({"entries": []}))
    third = message(config, route, "c", "第三句话", stamp=102)
    next_batch = call(config, route, "cognition_prepare", force=True)
    assert next_batch["state"] == "prepared"
    assert {row["seq"] for row in next_batch["sources"]} == {third}


def test_roll_retries_are_bounded_across_reopens_and_forced_kicks(tmp_path, monkeypatch):
    config = setup(tmp_path)
    route = 'qq-group-123456'
    clock = time.time()
    monkeypatch.setattr(native_cognition, 'time', SimpleNamespace(time=lambda: clock))
    seqs = [message(config, route, s, s) for s in ('first', 'second')]
    batch_id = call(config, route, 'cognition_prepare')['batch_id']
    message(config, route, 'third', 'pending next batch')
    previous = None
    for attempt, wait in enumerate([300, 600, None], 1):
        prepared = call(config, route, 'cognition_prepare', force=True)
        assert prepared['batch_id'] == batch_id and prepared['attempts'] == attempt - 1
        assert [s['seq'] for s in prepared['sources']] == seqs
        task = 'action-' + str(uuid4())
        for incoming in [task, task, 'action-' + str(uuid4())]:
            claim = call(config, route, 'cognition_dispatched', batch_id=batch_id, task_id=incoming)
            assert claim['task_id'] == task and claim['attempts'] == attempt
        if previous:
            stale = call(config, route, 'cognition_failed', batch_id=batch_id, task_id=previous)
            assert stale['state'] == 'dispatched' and stale['task_id'] == task
        previous = task
        call(config, route, 'cognition_failed', batch_id=batch_id, task_id=task, reason='rolled-task-without-apply')
        clock += 1
        duplicate = call(config, route, 'cognition_failed', batch_id=batch_id, task_id=task, reason='duplicate')
        assert duplicate['last_error'] == 'rolled-task-without-apply'
        if wait:
            clock += wait - 2
            due = call(config, route, 'cognition_due')
            assert due['reason'] == 'retry-backoff' and due['retry_at'] == clock + 1
            assert call(config, route, 'cognition_prepare', force=True, reclaim_stale=True)['state'] == 'not_due'
            clock += 1
            assert call(config, route, 'cognition_due')['reason'] == 'failed-retry'
    clock += 7 * 86400
    for action in ['cognition_due', 'cognition_prepare']:
        blocked = call(config, route, action, force=True, reclaim_stale=True)
        assert blocked['state'] == 'not_due' and blocked['reason'] == 'retry-exhausted'
        assert blocked['attempts'] == 3 and blocked['batch_id'] == batch_id
    with sqlite3.connect(config['corpus_db']) as db:
        assert db.execute('SELECT state,after_seq,through_seq FROM cognition_batches').fetchall() == [('failed', 0, seqs[-1])]
    # An unavailable provider in one scene cannot consume the next scene's budget.
    other = 'qq-group-222222'
    message(config, other, 'other', 'unrelated')
    assert call(config, other, 'cognition_prepare', force=True)['attempts'] == 0


def test_applied_batch_wins_over_late_failure_and_next_batch_gets_new_budget(tmp_path):
    config = setup(tmp_path)
    route = 'qq-group-123456'
    message(config, route, 'a', 'first')
    batch_id = call(config, route, 'cognition_prepare', force=True)['batch_id']
    task = 'action-' + str(uuid4())
    call(config, route, 'cognition_dispatched', batch_id=batch_id, task_id=task)
    result = call(config, route, 'cognition_apply', batch_id=batch_id, task_id=task,
                  source_model='fixture', payload={'entries': []})
    assert result['state'] == 'applied'
    assert call(config, route, 'cognition_failed', batch_id=batch_id, task_id=task)['state'] == 'applied'
    new = message(config, route, 'b', 'second')
    next_batch = call(config, route, 'cognition_prepare', force=True)
    assert next_batch['attempts'] == 0 and [s['seq'] for s in next_batch['sources']] == [new]


def test_existing_exhausted_batch_requires_explicit_single_recovery(tmp_path):
    from scripts.retry_cognition_batch import grant_once

    config = setup(tmp_path)
    path = Path(config['corpus_db'])
    route = 'qq-group-123456'
    message(config, route, 'old', 'retained')
    prepared = call(config, route, 'cognition_prepare', force=True)
    batch_id = prepared['batch_id']
    with sqlite3.connect(path) as db:
        db.execute("UPDATE cognition_batches SET state='failed',attempts=2305 WHERE id=?", (batch_id,))
    assert call(config, route, 'cognition_prepare', force=True, retry_once=True)['reason'] == 'retry-exhausted'
    assert not grant_once(path, batch_id, 2304)
    assert grant_once(path, batch_id, 2305)
    assert not grant_once(path, batch_id, 2305)
    assert call(config, route, 'cognition_due')['state'] == 'due'
    retry = call(config, route, 'cognition_prepare')
    assert retry['batch_id'] == batch_id and retry['sources'] == prepared['sources']
    task = 'action-' + str(uuid4())
    assert call(config, route, 'cognition_dispatched', batch_id=batch_id, task_id=task)['attempts'] == 2306
    call(config, route, 'cognition_failed', batch_id=batch_id, task_id=task)
    assert not grant_once(path, batch_id, 2305)
    assert call(config, route, 'cognition_due')['reason'] == 'retry-exhausted'


def test_pre_upgrade_database_keeps_five_exhausted_batches_across_worker_restarts(tmp_path):
    import subprocess
    import sys
    from contextlib import closing
    from soyo.platform import worker_environment

    folder = tmp_path / '旧库 with spaces'
    folder.mkdir()
    config = setup(folder)
    path = Path(config['corpus_db'])
    routes = [f'qq-group-{100000 + i}' for i in range(5)]
    batches = []
    for route in routes:
        message(config, route, 'event', 'synthetic old source')
        batches.append(call(config, route, 'cognition_prepare', force=True)['batch_id'])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE cognition_batches SET state='failed',attempts=12,last_error='previous'")
        for column in ('dispatched_at', 'retry_once'):
            db.execute('ALTER TABLE cognition_batches DROP COLUMN ' + column)
        saved = db.execute('SELECT id,route,sources,after_seq,through_seq,attempts,last_error FROM cognition_batches ORDER BY id').fetchall()

    def worker(*args):
        return subprocess.run([sys.executable, '-B', *args], cwd=Path(__file__).resolve().parents[2],
                              capture_output=True, encoding='utf-8', env=worker_environment(), timeout=30, check=True)

    code = ("import sys,json; from soyo.qq import native_memory; c,r=json.loads(sys.argv[1]); "
            "print(json.dumps([native_memory.call(c,dict(action='cognition_due', route_id=x, "
            "sender_id='100002', message_type='group')) for x in r]))")
    def restart():
        return json.loads(worker('-c', code, json.dumps([config, routes])).stdout)

    for _ in range(2):
        assert [r['reason'] for r in restart()] == ['retry-exhausted'] * 5
    worker('-m', 'scripts.retry_cognition_batch', '--db', str(path), '--batch-id', batches[2], '--expect-attempts', '12')
    assert [r['state'] for r in restart()] == ['not_due', 'not_due', 'due', 'not_due', 'not_due']
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT id,route,sources,after_seq,through_seq,attempts,last_error FROM cognition_batches ORDER BY id').fetchall() == saved
        assert db.execute('SELECT SUM(retry_once),SUM(dispatched_at) FROM cognition_batches').fetchone() == (1, 0)
        assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)


def test_due_window_consolidates_low_traffic_without_a_bot_reply(tmp_path):
    config = setup(tmp_path)
    route = "qq-group-123456"
    message(config, route, "old-1", "很久以前的一句话", stamp=int(time.time()) - 7200)
    due = call(config, route, "cognition_due")
    assert due["state"] == "due" and due["reason"] == "idle"
    prepared = call(config, route, "cognition_prepare", force=True)
    assert prepared["state"] == "prepared"
    call(config, route, "cognition_apply", batch_id=prepared["batch_id"], source_model="fixture",
         payload=json.dumps({"entries": []}))
    assert call(config, route, "cognition_due")["state"] == "not_due"


def test_source_bound_summary_is_kept_and_withdrawn_with_its_sources(tmp_path):
    config = setup(tmp_path)
    route = "qq-group-123456"
    seq = message(config, route, "summary-1", "今天聊了音乐", stamp=100)
    call(config, route, "record_summary", summary="今天的音乐话题", source_seq=seq, source_seqs=[seq])
    call(config, route, "record_summary", summary="旧的无来源摘要")
    latest = message(config, route, "summary-2", "现在呢", stamp=101)
    context = call(config, route, "context", **{"event_id": "summary-2", "occurred_at": 101})
    assert [row["summary"] for row in context["summaries"]] == ["今天的音乐话题"]
    native_memory.call(config, {"action": "platform_event", "route_id": route, "sender_id": "100002",
        "event": {"notice_type": "group_recall", "group_id": "123456", "message_id": "summary-1"}})
    context = call(config, route, "context", **{"event_id": "summary-2", "occurred_at": 101})
    assert context["summaries"] == []


def legacy_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE long_term_entries (
            id INTEGER PRIMARY KEY, category TEXT, key TEXT, value TEXT, confidence REAL,
            retrieval_count INTEGER, last_retrieved REAL, ttl_days INTEGER, created_at REAL,
            updated_at REAL, memory_type TEXT, salience REAL, active INTEGER, deleted_at TEXT);
        CREATE TABLE core_memories (
            id INTEGER PRIMARY KEY, category TEXT, content TEXT, source TEXT, occurred_at REAL,
            created_at REAL, updated_at REAL, active INTEGER, deleted_at REAL);
        CREATE TABLE wiki_entries (
            id INTEGER PRIMARY KEY, source_url TEXT, title TEXT, section TEXT, content TEXT,
            created_at REAL, updated_at REAL);
        CREATE TABLE memory_edges (
            id INTEGER PRIMARY KEY, src_id INTEGER, dst_id INTEGER, relation TEXT, weight REAL, created_at TEXT);
    """)
    db.execute("INSERT INTO long_term_entries VALUES(1,'user_preferences','night','主人喜欢深夜工作',.9,3,100,0,100,100,'semantic',.8,1,NULL)")
    db.execute("INSERT INTO long_term_entries VALUES(2,'qzone','outing','一次公开动态经历',.8,0,0,0,100,100,'episodic',.6,1,NULL)")
    db.execute("INSERT INTO core_memories VALUES(1,'人物','主人是信任的人','legacy',100,100,100,1,NULL)")
    db.execute("INSERT INTO wiki_entries VALUES(1,'https://example.invalid','音乐笔记','notes','和弦与节奏',100,100)")
    db.execute("INSERT INTO memory_edges VALUES(1,1,2,'related',.5,'100')")
    db.commit(); db.close()


def test_legacy_stage_apply_is_append_only_and_idempotent(tmp_path):
    config = setup(tmp_path)
    legacy_db(config["legacy_memory_db"])
    route = "qq-private-100001"
    before = Path(config["corpus_db"])
    assert not before.exists() or before.stat().st_size >= 0
    staged = call(config, route, "legacy_stage", target_path=str(tmp_path / "stage.db"))
    assert staged["state"] == "completed" and staged["legacy_read_only"] is True
    assert staged["long_term"]["facts_created"] == 2
    assert staged["long_term"]["memories_created"] == 2
    assert staged["core"]["memories_created"] == 1
    assert staged["wiki"]["memories_created"] == 1
    assert staged["edges"]["created"] == 1
    # Staging must not touch the production corpus.
    with sqlite3.connect(config["corpus_db"]) as db:
        assert db.execute("SELECT COUNT(*) FROM cognition").fetchone()[0] == 0
    applied = call(config, route, "legacy_apply", confirm="append-only")
    assert applied["state"] == "completed"
    with sqlite3.connect(config["corpus_db"]) as db:
        assert db.execute("SELECT COUNT(*) FROM facts WHERE scope='owner'").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM cognition WHERE model LIKE 'legacy-import:%'").fetchone()[0] == 4
        assert db.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[0] == 1
    duplicate = call(config, route, "legacy_apply", confirm="append-only")
    assert duplicate["long_term"]["duplicates"] >= 2
    with sqlite3.connect(config["corpus_db"]) as db:
        assert db.execute("SELECT COUNT(*) FROM facts WHERE scope='owner'").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM cognition WHERE model LIKE 'legacy-import:%'").fetchone()[0] == 4


def test_legacy_apply_requires_explicit_confirmation(tmp_path):
    config = setup(tmp_path)
    legacy_db(config["legacy_memory_db"])
    try:
        call(config, "qq-private-100001", "legacy_apply")
    except ValueError as error:
        assert "confirm=append-only" in str(error)
    else:
        raise AssertionError("legacy apply accepted without confirmation")


def test_stale_dispatched_batch_becomes_due_for_reclaim(tmp_path):
    config = setup(tmp_path)
    route = "qq-group-123456"
    message(config, route, "a", "第一句话", stamp=100)
    message(config, route, "b", "第二句话", stamp=101)
    prepared = call(config, route, "cognition_prepare", force=True)
    assert prepared["state"] == "prepared"
    batch_id = prepared["batch_id"]
    call(config, route, "cognition_dispatched", batch_id=batch_id,
         task_id="action-00000000-0000-0000-0000-000000000000")
    # A fresh dispatch is genuinely in flight and must not be stolen.
    assert call(config, route, "cognition_due")["state"] == "in_flight"
    with sqlite3.connect(config["corpus_db"]) as db:
        db.execute("UPDATE cognition_batches SET created_at=? WHERE id=?", (time.time() - 1000, batch_id))
    # Age the actual dispatch, not the original source window. A retry may be
    # brand new even when its source batch was created days ago.
    assert call(config, route, 'cognition_due')['state'] == 'in_flight'
    with sqlite3.connect(config['corpus_db']) as db:
        db.execute('UPDATE cognition_batches SET dispatched_at=0 WHERE id=?', (batch_id,))  # legacy row
    # Once stale, due() must surface it so the roller can call
    # cognition_prepare(reclaim_stale=true); otherwise it stays in_flight forever.
    due = call(config, route, "cognition_due")
    assert due["state"] == "due" and due["reason"] == "stale-dispatch"
    message(config, route, 'newer', 'newer input')
    for attempt in (2, 3):
        retry = call(config, route, 'cognition_prepare', reclaim_stale=True)
        assert retry['batch_id'] == batch_id and retry['sources'] == prepared['sources']
        claim = call(config, route, 'cognition_dispatched', batch_id=batch_id, task_id='action-' + str(uuid4()))
        assert claim['attempts'] == attempt
        assert call(config, route, 'cognition_due')['state'] == 'in_flight'
        with sqlite3.connect(config['corpus_db']) as db:
            db.execute('UPDATE cognition_batches SET dispatched_at=dispatched_at-1000 WHERE id=?', (batch_id,))
    assert call(config, route, 'cognition_due')['reason'] == 'retry-exhausted'
    assert call(config, route, 'cognition_prepare', reclaim_stale=True)['reason'] == 'retry-exhausted'


def _context(config, route, sender, query):
    return native_memory.call(config, {
        "action": "context", "route_id": route, "sender_id": sender,
        "message_type": "group", "query": query,
        "event_id": "probe-" + query, "occurred_at": 999,
    })


def test_person_profile_is_speaker_scoped_and_survives_across_groups(tmp_path):
    config = setup(tmp_path)
    group_a, group_b = "qq-group-111111", "qq-group-222222"
    seq = message(config, group_a, "person-1", "我喜欢喝红茶", stamp=100, sender="200002")
    prepared = call(config, group_a, "cognition_prepare", force=True)
    result = call(config, group_a, "cognition_apply", batch_id=prepared["batch_id"],
                  source_model="fixture", payload=json.dumps({"entries": [{
                      "kind": "person", "key": "profile", "body": "喜欢喝红茶",
                      "sources": [seq], "person_id": "200002",
                      "visibility": "shareable", "confidence": .9, "salience": .8,
                  }]}, ensure_ascii=False))
    assert result["state"] == "applied"
    with sqlite3.connect(config["corpus_db"]) as db:
        row = db.execute("SELECT scope,visibility FROM cognition WHERE kind='person'").fetchone()
        assert row == ("person:200002", "shareable")
        assert db.execute("SELECT person_id FROM people WHERE person_id='200002'").fetchone()
    assert call(config, group_a, "memory_maintenance")["withdrawn"] == 0
    same = _context(config, group_b, "200002", "红茶")
    assert any("红茶" in item["text"] for item in same["memory_surface"]["candidates"])
    assert same["people"][0]["person_id"] == "200002"
    other = _context(config, group_b, "200003", "红茶")
    assert not any("红茶" in item["text"] for item in other["memory_surface"]["candidates"])


def test_person_profile_does_not_export_dm_or_scene_private_sources(tmp_path):
    config = setup(tmp_path)
    dm, group_a, group_b = "qq-private-200002", "qq-group-111111", "qq-group-222222"
    for route, key, visibility, kind in (
            (dm, "dm-only-phrase", "shareable", "private"),
            (group_a, "local-only-phrase", "private", "group")):
        seq = message(config, route, key, key, sender="200002", message_type=kind)
        prepared = call(config, route, "cognition_prepare", force=True)
        call(config, route, "cognition_apply", batch_id=prepared["batch_id"], payload={"entries": [{
            "kind": "person", "key": key, "body": key, "display_name": key,
            "sources": [seq], "person_id": "200002", "visibility": visibility,
        }]})
        projected = _context(config, group_b, "200002", key)["memory_surface"]
        assert not any(key in entry["text"] for entry in projected["candidates"])
        assert key not in json.dumps(projected["people"])
    local = _context(config, group_a, "200002", "local-only-phrase")["memory_surface"]
    assert any(item["provenance"] == "person-memory" for item in local["candidates"])


def test_elsewhere_episode_is_anonymous_opt_in_and_nsfw_sealed(tmp_path):
    config = setup(tmp_path)
    group_a, group_b = "qq-group-111111", "qq-group-222222"

    def apply_episode(event, text, key, share_level, content_class="normal"):
        seq = message(config, group_a, event, text, stamp=100)
        prepared = call(config, group_a, "cognition_prepare", force=True)
        return call(config, group_a, "cognition_apply", batch_id=prepared["batch_id"],
                    source_model="fixture", payload=json.dumps({"entries": [{
                        "kind": "episode", "key": key, "body": text, "sources": [seq],
                        "share_level": share_level, "content_class": content_class,
                        "confidence": .9, "salience": .8,
                    }]}, ensure_ascii=False))

    apply_episode("epi-cat", "有人提到猫很可爱", "cat", 1)
    first = _context(config, group_b, "200003", "猫很可爱")
    elsewhere = [item for item in first["memory_surface"]["candidates"]
                 if (item.get("metadata") or {}).get("elsewhere")]
    assert elsewhere and "猫" in elsewhere[0]["text"] and "别处" in elsewhere[0]["text"]
    second = _context(config, group_b, "200003", "猫很可爱")
    assert not any((item.get("metadata") or {}).get("elsewhere")
                   for item in second["memory_surface"]["candidates"])

    apply_episode("epi-dog", "有人提到狗很可爱", "dog", 0)
    assert not any((item.get("metadata") or {}).get("elsewhere")
                   for item in _context(config, group_b, "200003", "狗很可爱")["memory_surface"]["candidates"])

    apply_episode("epi-wine", "有人提到酒很好喝", "wine", 1, "nsfw")
    assert not any((item.get("metadata") or {}).get("elsewhere")
                   for item in _context(config, group_b, "200003", "酒很好喝")["memory_surface"]["candidates"])
    assert all(item["source"] != "episode"
               for item in _context(config, group_a, "200003", "酒很好喝")["memory_surface"]["candidates"])

    apply_episode("epi-retract", "有人提到晚霞绚烂", "sunset", 1)
    call(config, group_a, "platform_event", event={"notice_type": "group_recall", "group_id": "111111",
                                                "message_id": "epi-retract"})
    assert not any(item.get("metadata", {}).get("elsewhere")
                   for item in _context(config, group_b, "200003", "晚霞绚烂")["memory_surface"]["candidates"])
