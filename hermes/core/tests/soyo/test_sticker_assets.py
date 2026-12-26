import hashlib
from pathlib import Path
import pytest

from soyo.qq import media_cache, native_memory


def _config(tmp_path):
    return {"corpus_db": str(tmp_path / "corpus.sqlite"), "admin_ids": ["owner"],
            "media_root": str(tmp_path / "media"), "max_media_bytes": 1024 * 1024}


def _event(route, event, kind="market"):
    metadata = {"sticker": kind}
    if kind == "market":
        metadata.update(emoji_id="emoji-1", emoji_package_id="pack-1", key="key-1")
    return {"route_id": route, "event_id": event, "sender_id": "peer", "message_type": "group",
            "occurred_at": 1000, "text": "", "media": [{"kind": "image", "ref": "sticker-ref", "metadata": metadata}]}


def test_candidates_are_persisted_scene_bound_and_photos_are_excluded(tmp_path):
    config = _config(tmp_path)
    config["sticker_owner_groups"] = ["qq-group-1"]
    route = "qq-group-1"
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(route, "photo", "photo"), config)
        native_memory.record_in(db, _event(route, "sticker"), config)
        args = {"route_id": route, "sender_id": "peer", "message_type": "group"}
        candidates = native_memory._sticker_candidates(db, config, args, 1000)
        assert len(candidates) == 1
        assert candidates[0]["message_id"] == "sticker"
        assert candidates[0]["media_index"] == 0
        assert db.execute("SELECT COUNT(*) FROM sticker_candidates").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM sticker_assets").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM sticker_pool").fetchone()[0] == 1
        assert native_memory._sticker_candidates(db, config, {**args, "route_id": "qq-group-2"}, 1000) == []


def test_keep_requires_candidate_and_look_evidence_and_market_ids(tmp_path):
    config = _config(tmp_path)
    config["sticker_owner_groups"] = ["qq-group-1"]
    route = "qq-group-1"
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(route, "sticker"), config)
        args = {"route_id": route, "sender_id": "peer", "message_type": "group", "op": "keep",
                "name": "笑", "note": "合适时用", "candidate": "market:emoji-1",
                "looked": True, "look_evidence": "read_image:turn-1"}
        with pytest.raises(ValueError, match="CANDIDATE_GONE"):
            native_memory.sticker_call(db, config, args, 1000)
        candidate = native_memory._sticker_candidates(db, config, {k: args[k] for k in ("route_id", "sender_id", "message_type")}, 1000)[0]
        args["candidate"] = candidate["candidate"]
        with pytest.raises(ValueError, match="LOOK_EVIDENCE_REQUIRED"):
            native_memory.sticker_call(db, config, {**args, "looked": False}, 1000)
        assert native_memory.sticker_call(db, config, args, 1000)["state"] == "kept"
        assert native_memory.sticker_call(db, config, args, 1000)["state"] == "already_kept"
        metadata = db.execute("SELECT metadata FROM sticker_assets").fetchone()[0]
        assert '"emoji_id": "emoji-1"' in metadata


def test_legacy_schema_is_preserved_and_scope_shelves_are_separate(tmp_path):
    config = _config(tmp_path)
    with native_memory.connect(config) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stickers'").fetchone()
        with pytest.raises(ValueError, match="SCENE_DENIED"):
            native_memory.sticker_call(db, config, {"route_id": "qq-private-peer", "sender_id": "peer",
                "message_type": "private", "op": "drop", "name": "笑"}, 1000)
        db.execute("INSERT INTO sticker_shelf(shelf_owner,name,asset_id,note,kept_at) VALUES('owner','owner-only','market:x','note',1)")
        db.execute("INSERT INTO stickers(name,fingerprint,kind,metadata,note,kept_at,scope) VALUES('owner-only','market:x','market','{}','note',1,'owner')")
        group = {"route_id": "qq-group-1", "sender_id": "peer", "message_type": "group"}
        assert native_memory._sticker_context(db, config, group, 2)["shelf"] == []
        with pytest.raises(ValueError, match="NOT_ON_SHELF"):
            native_memory.sticker_call(db, config, {**group, "op": "drop", "name": "owner-only"}, 2)


def test_ordinary_group_can_keep_only_into_group_shelf(tmp_path):
    config = _config(tmp_path)
    route = "qq-group-1"
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(route, "sticker"), config)
        context = {"route_id": route, "sender_id": "peer", "message_type": "group"}
        candidate = native_memory._sticker_candidates(db, config, context, 1000)[0]
        result = native_memory.sticker_call(db, config, {**context, "op": "keep", "candidate": candidate["candidate"],
            "name": "群用表情", "note": "群内", "looked": True, "look_evidence": "read_image:turn"}, 1000)
        assert result["state"] == "kept"
        assert db.execute("SELECT shelf_owner FROM sticker_shelf").fetchone()[0] == route


def test_market_usage_is_receipt_scoped_and_same_name_is_scene_local(tmp_path):
    config = _config(tmp_path)
    first = "qq-group-1"
    second = "qq-group-2"
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(first, "one"), config)
        native_memory.record_in(db, _event(second, "two"), config)
        contexts = [
            {"route_id": first, "sender_id": "peer", "message_type": "group"},
            {"route_id": second, "sender_id": "peer", "message_type": "group"},
        ]
        for context in contexts:
            candidate = native_memory._sticker_candidates(db, config, context, 1000)[0]
            result = native_memory.sticker_call(db, config, {**context, "op": "keep",
                "candidate": candidate["candidate"], "name": "同名", "note": "本群用",
                "looked": True, "look_evidence": "read_image:" + candidate["message_id"]}, 1000)
            assert result["state"] == "kept"
        assert db.execute("SELECT COUNT(*) FROM sticker_shelf WHERE name='同名'").fetchone()[0] == 2
        resolved = native_memory.sticker_call(db, config, {**contexts[0], 'op': 'resolve', 'name': '同名'}, 1001)
        usage = {**contexts[0], 'op': 'mark_sent', 'name': '同名', 'asset_id': resolved['asset_id']}
        with pytest.raises(ValueError, match='RECEIPT_REQUIRED'):
            native_memory.sticker_call(db, config, usage, 1001)
        usage.update(publication_id='fixture-publication', platform_message_id=42)
        assert native_memory.sticker_call(db, config, {**usage, 'asset_id': 'wrong'}, 1001)['state'] == 'missing'
        assert native_memory.sticker_call(db, config, usage, 1001)['state'] == 'sent'
    with native_memory.connect(config) as db:
        assert native_memory.sticker_call(db, config, usage, 1002)['state'] == 'duplicate'
        counts = {row["shelf_owner"]: row["sent"] for row in db.execute(
            "SELECT shelf_owner,sent FROM sticker_shelf WHERE name='同名'")}
        assert counts == {first: 1, second: 0}


def test_owner_group_members_cannot_see_or_modify_the_owner_shelf(tmp_path):
    config = {**_config(tmp_path), 'owner_group_ids': ['1']}
    group = dict(route_id='qq-group-1', sender_id='peer', message_type='group')
    owner = {**group, 'sender_id': 'owner'}
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(group['route_id'], 'one'), config)
        candidate = native_memory._sticker_candidates(db, config, owner, 1000)[0]
        native_memory.sticker_call(db, config, dict(owner, op='keep', candidate=candidate['candidate'],
            name='私有', note='仅主人', looked=True, look_evidence='read_image:one:0'), 1000)
        assert native_memory._sticker_context(db, config, group, 1000)['shelf'] == []
        assert native_memory.sticker_call(db, config, dict(group, op='resolve', name='私有'), 1000)['state'] == 'missing'
        with pytest.raises(ValueError, match='NOT_ON_SHELF'):
            native_memory.sticker_call(db, config, dict(group, op='drop', name='私有'), 1000)
        assert native_memory.sticker_call(db, config, dict(owner, op='resolve', name='私有'), 1000)['state'] == 'resolved'


def test_shared_market_id_preserves_per_scene_metadata_after_reopen(tmp_path):
    config = _config(tmp_path)
    with native_memory.connect(config) as db:
        for n in ('1', '2'):
            event = _event('qq-group-' + n, n)
            event['media'][0]['metadata']['key'] = 'scene-' + n
            native_memory.record_in(db, event, config)
            candidate = native_memory._sticker_candidates(db, config, event, 1000)[0]
            native_memory.sticker_call(db, config, dict(event, op='keep', candidate=candidate['candidate'],
                name='笑', note='本群', looked=True, look_evidence='read_image:' + n + ':0'), 1000)
    with native_memory.connect(config) as db:
        for n in ('1', '2'):
            args = dict(_event('qq-group-' + n, n), op='resolve', name='笑')
            assert native_memory.sticker_call(db, config, args, 1001)['key'] == 'scene-' + n


def test_custom_keep_survives_cache_and_rejects_tampered_long_term_bytes(tmp_path):
    config = _config(tmp_path)
    route = "qq-group-1"
    source = tmp_path / "media" / "inbound.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"custom-sticker-bytes")
    source.chmod(0o600)
    ref = "custom-cache-ref"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    media_cache.record(config, ref, "image", {"path": str(source), "media_type": "image/png", "sha256": digest})
    with native_memory.connect(config) as db:
        native_memory.record_in(db, _event(route, "custom", "custom") | {
            "media": [{"kind": "image", "ref": ref, "metadata": {"sticker": "custom"}}]}, config)
        context = {"route_id": route, "sender_id": "peer", "message_type": "group"}
        candidate = native_memory._sticker_candidates(db, config, context, 1000)[0]
        native_memory.sticker_call(db, config, {**context, "op": "keep", "candidate": candidate["candidate"],
            "name": "长存", "note": "缓存删掉也能发", "looked": True,
            "look_evidence": "read_image:custom:0"}, 1000)
        resolved = native_memory.sticker_call(db, config, {**context, "op": "resolve", "name": "长存"}, 1000)
    Path(resolved["path"]).write_bytes(b"tampered")
    source.unlink()
    media_cache.index_path(config, ref).unlink()
    with native_memory.connect(config) as db:
        assert native_memory.sticker_call(db, config, {**context, "op": "resolve", "name": "长存"}, 1000)["state"] == "unavailable"
