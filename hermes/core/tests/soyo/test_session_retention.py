"""Retention runs before the Host opens sessions; it must never delete logs."""
from __future__ import annotations

import os
import json
import time

from soyo.app.retention import apply_retention


def _session(home, parent, name, *, age_days=10, size=64):
    path = home / "sessions" / parent / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "session.v4.jsonl.zstd").write_bytes(b"x" * size)
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


def test_retention_keeps_recent_and_moves_only_old_sessions(tmp_path):
    home = tmp_path / "instance"
    newest = _session(home, "--workspace--", "soyo-action-newest", age_days=0)
    recent = _session(home, "--workspace--", "soyo-action-recent", age_days=2)
    old = _session(home, "--workspace--", "soyo-action-old", age_days=10)
    role = _session(home, "--automation--", "soyo-automation-role-old", age_days=30)
    automation = _session(home, "--automation--", "qqbot-automation", age_days=0, size=4096)
    summary = apply_retention(home, {
        "action_session_keep": 2, "action_session_retention_days": 1,
        "automation_role_session_keep": 0, "automation_role_retention_days": 1,
        "automation_session_max_bytes": 1024,
    })
    assert summary["moved"]["action"] == 1
    assert summary["moved"]["role"] == 1
    assert summary["moved"]["automation"] == 1
    assert newest.exists()
    # Keep-by-count protects the newest even when it is older than the window.
    assert recent.exists()
    assert not old.exists()
    assert not role.exists()
    assert not automation.exists()
    assert list((home / "sessions-archive").rglob("session.v4.jsonl.zstd"))


def test_retention_archives_only_old_run_ledgers(tmp_path):
    home = tmp_path / "instance"
    runs = home / "qq-native" / "automation" / "runs"
    runs.mkdir(parents=True)
    old = runs / ("a" * 64 + ".json")
    new = runs / ("b" * 64 + ".json")
    stale_tmp = runs / ("c" * 64 + ".json.tmp")
    for path in (old, new, stale_tmp):
        path.write_text(json.dumps({'state': 'completed', 'id': path.stem}))
    stamp = time.time() - 40 * 86400
    os.utime(old, (stamp, stamp))
    os.utime(stale_tmp, (stamp, stamp))
    summary = apply_retention(home, {"automation_run_retention_days": 7})
    assert summary["moved"]["runs"] == 1
    assert summary["moved"]["tmp"] == 1
    assert not old.exists()
    assert not stale_tmp.exists()
    assert new.exists()
    assert list((home / "qq-native" / "automation" / "runs-archive").rglob("*.json"))


def test_retention_preserves_pending_evidence_and_existing_archives(tmp_path):
    runs = tmp_path / 'automation/runs'
    runs.mkdir(parents=True)
    now = time.time()
    for i, state in enumerate(['queued_external', 'effect_started', 'unknown', 'running', 'completed', 'failed']):
        path = runs / (str(i) * 64 + '.json')
        row = {'id': path.stem, 'state': state}
        if i == 4:
            row['feishu'] = {'state': 'effect_started'}
        path.write_text(json.dumps(row))
        os.utime(path, (1, 1))
    collision = runs.parent / 'runs-archive' / time.strftime('%Y%m', time.localtime(now)) / path.name
    collision.parent.mkdir(parents=True)
    collision.write_bytes(b'first generation')
    bad = runs / ('a' * 64 + '.json')
    bad.write_bytes(b'{')
    os.utime(bad, (1, 1))
    task = tmp_path / 'qq-native/actions/action-old.json'
    task.parent.mkdir(parents=True)
    task.write_text(json.dumps({'id': task.stem, 'state': 'waiting_character', 'child_session_id': 'soyo-action-old'}))
    child = _session(tmp_path, 'actions', 'soyo-action-old')
    role = _session(tmp_path, 'roles', 'soyo-automation-role-' + '0' * 64)
    clock = _session(tmp_path, 'clock', 'custom-automation')
    assert apply_retention(tmp_path, {'profile': 'custom', 'action_session_keep': 0,
        'automation_role_session_keep': 0, 'automation_session_max_bytes': 1}, now=now)['total'] == 0
    assert all(p.exists() for p in [child, role, clock, path, bad])
    assert len(list(runs.iterdir())) == 7 and collision.read_bytes() == b'first generation'
