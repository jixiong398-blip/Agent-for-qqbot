# SPDX-License-Identifier: MIT
"""Deterministic retention for native DSH session logs and automation ledgers.

The host keeps every delegated child session attached to its workspace.  A
mature deployment can accumulate thousands of finished action sessions, and a
workspace-header index over that set makes every archive/create cycle expensive.
This module runs before the Host starts (while no session is open) and moves
old session directories to an archive tree. The original logs remain readable
under ``sessions-archive/``. Only stale temporary ledger files are removed.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from soyo.platform import is_link

SETTLED = {"completed", "failed", "blocked", "skipped", "silent", "cancelled"}
DEFAULT_KEEP_ACTION = 24
DEFAULT_KEEP_ROLE = 10
DEFAULT_AUTOMATION_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_RUN_DAYS = 7.0


def _stamp(now: float) -> str:
    return time.strftime("%Y%m", time.localtime(now))


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _session_dirs(root: Path):
    if is_link(root):
        return
    try:
        parents = list(root.iterdir())
    except FileNotFoundError:
        return
    for parent in parents:
        if is_link(parent) or not parent.is_dir():
            continue
        try:
            children = list(parent.iterdir())
        except OSError:
            continue
        for child in children:
            if not is_link(child) and child.is_dir():
                yield parent, child


def _move_session(parent: Path, child: Path, target_root: Path, bucket: str, now: float) -> bool:
    target = target_root / bucket / (_stamp(now)) / (parent.name + "__" + child.name)
    try:
        if any(is_link(path) for path in (target_root, target_root / bucket, target.parent)):
            return False
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.exists():
            target = target.with_name(target.name + '-' + str(time.time_ns()))
        child.rename(target)
        return True
    except OSError:
        return False


def _automation_session(home: Path, profile: str):
    root = home / "sessions"
    for parent, child in _session_dirs(root):
        if child.name == profile + "-automation":
            return parent, child
    return None


def _session_bytes(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
            except OSError:
                pass
    return total


def _ledger(path):
    try:
        if not is_link(path) and path.is_file() and path.stat().st_size <= 512 * 1024:
            row = json.loads(path.read_bytes())
            if isinstance(row, dict) and row.get('id') == path.stem:
                return row
    except (ValueError, OSError, RecursionError):
        pass
    return {}


def _settled(row):
    notice = row.get('feishu')
    return (isinstance(row.get('state'), str) and row['state'] in SETTLED and
            (notice is None or isinstance(notice, dict) and notice.get('state') in
             ('platform_accepted', 'failed', 'blocked', 'not_configured_or_silent')))


def apply_retention(home: Path | str, config: dict | None = None, *, now: float | None = None):
    """Archive old session directories and automation run ledgers.

    Called by the supervisor before the Host starts.  Returns a small summary
    for the manager log; every step is best-effort and idempotent.
    """
    home = Path(home)
    config = config or {}
    now = time.time() if now is None else float(now)
    moved = {"action": 0, "role": 0, "automation": 0, "runs": 0, "tmp": 0}
    sessions = home / "sessions"
    archive = home / "sessions-archive"
    keep_action = max(0, int(config.get("action_session_keep", DEFAULT_KEEP_ACTION)))
    keep_role = max(0, int(config.get("automation_role_session_keep", DEFAULT_KEEP_ROLE)))

    automation_root = Path(config.get('automation_root') or (home / 'automation'))
    runs = automation_root / 'runs'
    if not runs.exists():
        runs = home / 'qq-native' / 'automation' / 'runs'
    action_root = home / 'qq-native' / 'actions'
    if is_link(home / 'qq-native') or is_link(runs) or is_link(runs.parent) or is_link(action_root):
        return {'moved': moved, 'total': 0}
    entries = list(runs.iterdir()) if runs.exists() else []
    pending, settled_runs = set(), set()
    for entry in entries:
        if not re.fullmatch(r'[a-f0-9]{64}\.json', entry.name):
            continue
        row = _ledger(entry)
        if _settled(row):
            settled_runs.add(entry)
        else:
            pending.add('soyo-automation-role-' + entry.stem)
            pending.update(row[key] for key in ('child_session_id', 'role_session_id') if isinstance(row.get(key), str))
    for entry in action_root.glob('action-*.json'):
        task = _ledger(entry)
        if not task:  # Unreadable evidence cannot prove that any child is idle.
            return {'moved': moved, 'total': 0}
        if not _settled(task):
            pending.update(task[key] for key in ('child_session_id', 'parent_session') if isinstance(task.get(key), str))

    actions: list[tuple[float, Path, Path]] = []
    roles: list[tuple[float, Path, Path]] = []
    for parent, child in _session_dirs(sessions):
        if child.name.startswith("soyo-action-"):
            actions.append((_mtime(child), parent, child))
        elif child.name.startswith("soyo-automation-role-"):
            roles.append((_mtime(child), parent, child))

    actions.sort(key=lambda item: item[0], reverse=True)
    for index, (modified, parent, child) in enumerate(actions):
        if index < keep_action or child.name in pending:
            continue
        if _move_session(parent, child, archive, "actions", now):
            moved["action"] += 1

    roles.sort(key=lambda item: item[0], reverse=True)
    for index, (modified, parent, child) in enumerate(roles):
        if index < keep_role or child.name in pending:
            continue
        if _move_session(parent, child, archive, "automation-roles", now):
            moved["role"] += 1

    # A runaway automation session is rotated while the Host is stopped; the
    # schedule keeps the same session id and DSH creates a fresh generation.
    found = _automation_session(home, config.get('profile', 'qqbot'))
    if found and not pending:
        parent, child = found
        limit = int(config.get("automation_session_max_bytes", DEFAULT_AUTOMATION_MAX_BYTES))
        if _session_bytes(child) > limit:
            if _move_session(parent, child, archive, "automation-sessions", now):
                moved["automation"] += 1

    # Automation run ledgers are audit records; only recent queued work needs
    # to be re-read on every host start.  Archive the rest by month.  The
    # deployment may route automation state under ``automation_root`` rather
    # than the migrated ``qq-native/automation`` tree.
    run_archive = runs.parent / 'runs-archive'
    run_days = max(0.0, float(config.get("automation_run_retention_days", DEFAULT_RUN_DAYS)))
    for entry in entries:
        if re.fullmatch(r'[a-f0-9]{64}\.json(?:\.[\w-]+)*\.tmp', entry.name) and not is_link(entry):
            if now - _mtime(entry) > 86400:
                try:
                    entry.unlink()
                    moved["tmp"] += 1
                except OSError:
                    pass
            continue
        if entry not in settled_runs:
            continue
        if now - _mtime(entry) < run_days * 86400:
            continue
        target = run_archive / _stamp(now) / entry.name
        try:
            if is_link(run_archive) or is_link(target.parent):
                continue
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # No overwrite on POSIX or Windows. A collision retains both records.
            os.link(entry, target)
            entry.unlink()
            moved["runs"] += 1
        except OSError:
            continue

    return {"moved": moved, "total": sum(moved.values())}


def describe(summary: dict) -> str:
    moved = summary.get("moved", {})
    parts = [f"{key}={value}" for key, value in moved.items() if value]
    return ", ".join(parts) if parts else "nothing to archive"
